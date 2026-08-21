"""Liveness and readiness.

Two endpoints, not one, because orchestrators ask two different questions:

* ``/health`` — *liveness*: "is this process wedged?"  It must not touch
  PostgreSQL or Redis.  If a dependency check were included here, a database
  blip would make every replica fail liveness, Kubernetes would restart them all
  at once, and a recoverable dependency incident would become a full outage.
* ``/ready``  — *readiness*: "can this process serve traffic?"  It checks the
  dependencies, and failing it removes the replica from the load balancer
  without killing it, so it rejoins automatically when the dependency recovers.

Both are unauthenticated (probes cannot log in) and both are deliberately terse:
they reveal whether a dependency is reachable, never versions, hostnames or
error text that would help someone map the deployment.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.api.dependencies import DbDep, RedisDep, SettingsDep
from app.core.logging import get_logger
from app.schemas.common import ApiModel

logger = get_logger(__name__)
router = APIRouter(tags=["health"])

#: A probe must fail fast.  If PostgreSQL takes longer than this to answer
#: ``SELECT 1``, the replica is not ready regardless of why.
PROBE_TIMEOUT_SECONDS = 2.0


class HealthResponse(ApiModel):
    status: str
    environment: str
    time: datetime
    #: Which build is actually running.
    #
    # Added because there was no way to tell from outside. A failed deploy leaves
    # the *previous* build serving traffic, so the platform can report a failure
    # while /health and /ready both answer perfectly -- and every symptom then
    # looks like a code bug rather than "you are talking to last week's code".
    # Diagnosing that cost real time; one field prevents it recurring.
    commit: str


class ReadyResponse(ApiModel):
    status: str
    checks: dict[str, str]
    time: datetime


def _running_commit() -> str:
    """The deployed commit, from whichever variable the platform provides.

    Render sets RENDER_GIT_COMMIT, Fly sets FLY_IMAGE_REF, and a plain Docker
    build can pass GIT_COMMIT. Falling back to "unknown" rather than raising:
    a liveness probe must never fail because build metadata is absent.
    """
    for variable in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_COMMIT", "FLY_IMAGE_REF"):
        value = os.getenv(variable)
        if value:
            return value[:12]
    return "unknown"


@router.get("/health", response_model=HealthResponse, summary="Liveness probe")
async def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(
        status="ok",
        environment=settings.ENVIRONMENT.value,
        time=datetime.now(timezone.utc),
        commit=_running_commit(),
    )


@router.get(
    "/ready",
    response_model=ReadyResponse,
    summary="Readiness probe (checks PostgreSQL and Redis)",
    responses={503: {"description": "A dependency is unavailable."}},
)
async def ready(
    response: Response, session: DbDep, redis: RedisDep
) -> ReadyResponse:
    checks: dict[str, str] = {}

    async def check_database() -> str:
        try:
            await asyncio.wait_for(
                session.execute(text("SELECT 1")), timeout=PROBE_TIMEOUT_SECONDS
            )
            return "ok"
        except asyncio.TimeoutError:
            return "timeout"
        except Exception as exc:  # noqa: BLE001 - probe must never raise
            logger.warning("readiness: database check failed", extra={"error": str(exc)})
            return "error"

    async def check_redis() -> str:
        try:
            await asyncio.wait_for(redis.ping(), timeout=PROBE_TIMEOUT_SECONDS)
            return "ok"
        except asyncio.TimeoutError:
            return "timeout"
        except Exception as exc:  # noqa: BLE001
            logger.warning("readiness: redis check failed", extra={"error": str(exc)})
            return "error"

    checks["database"], checks["redis"] = await asyncio.gather(
        check_database(), check_redis()
    )

    # PostgreSQL is required to serve anything.  Redis is not: without it the
    # live map stops updating and rate limiting degrades per RATE_LIMIT_FAIL_MODE,
    # but history, auth and every REST read still work.  Reporting not-ready for
    # a Redis outage would remove healthy capacity that can still serve most of
    # the product — so it is surfaced as "degraded" and the replica keeps
    # traffic.
    if checks["database"] != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        overall = "unavailable"
    elif checks["redis"] != "ok":
        overall = "degraded"
    else:
        overall = "ready"

    return ReadyResponse(
        status=overall, checks=checks, time=datetime.now(timezone.utc)
    )
