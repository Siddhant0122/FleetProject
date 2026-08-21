"""Centralised exception -> HTTP translation.

This is the *only* place in the application that decides a status code or builds
an error body.  Services raise domain errors; routes do not catch them.  The
benefits are concrete:

* one error envelope, so the frontend has one error path;
* no route can accidentally return a different shape;
* internal details cannot leak, because the leak-prone cases (database errors,
  unhandled exceptions) are handled here with a deliberate generic message and a
  full traceback in the logs;
* every error response carries the ``request_id``, so a user-reported failure is
  greppable.

The order of handlers matters: FastAPI dispatches on the most specific
registered exception class, so ``AppError`` catches our hierarchy while
``Exception`` is the final backstop.
"""

from __future__ import annotations

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.exceptions import AppError, RateLimitExceededError
from app.core.logging import get_log_context, get_logger

logger = get_logger(__name__)


def _request_id() -> str | None:
    value = get_log_context().get("request_id")
    return str(value) if value else None


def _envelope(
    *,
    code: str,
    message: str,
    status_code: int,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict = {"error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    request_id = _request_id()
    if request_id:
        body["error"]["request_id"] = request_id
    return JSONResponse(status_code=status_code, content=body, headers=headers or {})


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(RateLimitExceededError)
    async def _rate_limited(
        _request: Request, exc: RateLimitExceededError
    ) -> JSONResponse:
        # Retry-After is the standard signal; a client that honours it backs off
        # correctly without us having to document a custom field.
        return _envelope(
            code=exc.error_code,
            message=exc.message,
            status_code=exc.status_code,
            details=exc.details,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )

    @app.exception_handler(AppError)
    async def _app_error(_request: Request, exc: AppError) -> JSONResponse:
        # Expected failures: logged at INFO/WARNING, never with a traceback.
        # 5xx AppErrors (e.g. ServiceUnavailableError) are worth an ERROR.
        log = logger.error if exc.status_code >= 500 else logger.info
        log(
            "request failed",
            extra={
                "error_code": exc.error_code,
                "status_code": exc.status_code,
                "error_message": exc.message,
            },
        )
        return _envelope(
            code=exc.error_code,
            message=exc.message,
            status_code=exc.status_code,
            details=exc.details,
            headers=(
                {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Reshape Pydantic errors into our envelope.

        FastAPI's default 422 body is a bare ``{"detail": [...]}`` — a second
        error shape the client would have to handle separately.  The field
        errors are preserved (they are genuinely useful to a developer) but
        normalised, and ``input`` is dropped: echoing the submitted value back
        would reflect a rejected password into the response body and into any
        log that captures responses.
        """
        errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", ())[1:]) or "body",
                "message": err.get("msg", "invalid value"),
                "type": err.get("type", "value_error"),
            }
            for err in exc.errors()
        ]
        logger.info(
            "request validation failed", extra={"validation_error_count": len(errors)}
        )
        return _envelope(
            code="validation_error",
            message="Request validation failed.",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            details={"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        """Framework-raised HTTP errors (404 for an unknown path, 405, ...).

        Mapped into the same envelope so a typo'd URL returns the same shape as
        a business error.
        """
        code_map = {
            401: "authentication_failed",
            403: "authorization_failed",
            404: "resource_not_found",
            405: "method_not_allowed",
            413: "payload_too_large",
        }
        return _envelope(
            code=code_map.get(exc.status_code, "http_error"),
            message=str(exc.detail) if exc.detail else "Request failed.",
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(IntegrityError)
    async def _integrity_error(_request: Request, exc: IntegrityError) -> JSONResponse:
        """A constraint violation that no service translated.

        Reaching here means a real bug — every *expected* violation is caught
        and translated by the service that knows what it means.  So: full
        traceback to the logs, and a deliberately vague 409 to the client.  The
        database's own message can contain table names, column names and
        conflicting values, none of which belong in an API response.
        """
        logger.error("unhandled database constraint violation", exc_info=exc)
        return _envelope(
            code="resource_conflict",
            message="The request conflicts with existing data.",
            status_code=status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(SQLAlchemyError)
    async def _database_error(_request: Request, exc: SQLAlchemyError) -> JSONResponse:
        logger.error("database error", exc_info=exc)
        return _envelope(
            code="service_unavailable",
            message="A database error occurred. Please retry.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception) -> JSONResponse:
        """Final backstop.

        The client gets a generic message and a request id; the traceback goes
        to the logs only.  Returning ``str(exc)`` here is the single most common
        way applications leak file paths, SQL and secrets.
        """
        logger.error("unhandled exception", exc_info=exc)
        return _envelope(
            code="internal_error",
            message="An unexpected error occurred. Please contact support with "
            "the request id.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
