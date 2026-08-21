# =============================================================================
# Backend image — multi-stage.
#
# Two stages so the runtime image contains no compilers and no build caches.
# The practical effect is a smaller image and a smaller attack surface: a
# container with gcc and pip caches in it gives an attacker who achieves RCE a
# toolchain to work with.
# =============================================================================

# ---- builder ----------------------------------------------------------------
FROM python:3.12-slim AS builder

# Build-time only. asyncpg and bcrypt publish manylinux wheels for CPython 3.12,
# so this is a safety net for platforms without them (notably linux/arm64 on
# older base images) rather than something normally exercised.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

# A venv rather than --user: it is a single self-contained directory that copies
# cleanly into the runtime stage, with no dependence on the target image HOME.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Requirements first, before the source. This layer is then cached across every
# code change, which is the difference between a 5-second and a 90-second
# rebuild during development.
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# ---- runtime ----------------------------------------------------------------
FROM python:3.12-slim AS runtime

# libpq is NOT installed: the app talks to PostgreSQL through asyncpg, which
# implements the wire protocol in pure Python/Cython and needs no client
# library. psycopg[binary] (used only by Alembic) bundles its own.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin fleet

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONFAULTHANDLER=1 \
    PIP_NO_CACHE_DIR=1

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY --chown=fleet:fleet . .

# Non-root. A container process that does not need to write to the filesystem or
# bind a privileged port has no reason to be root, and this is the single
# cheapest container hardening measure there is.
# Executable bit set as root, before dropping privileges. The script itself
# arrived with the source via COPY above.
RUN chmod +x /app/docker-entrypoint.sh

USER fleet

# Documentation only. The platform-assigned ${PORT} is what actually gets
# bound at run time -- see CMD.
EXPOSE 8000

# Hits /health (liveness), which deliberately does NOT touch PostgreSQL or Redis.
# Probing readiness here would make a database blip restart every container at
# once, turning a recoverable dependency incident into a full outage.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT:-8000}/health" || exit 1

# One worker per container. Scaling is by container count, not by in-container
# workers: uvicorn --workers forks processes that would each start their own MQTT
# consumer and email worker inside one container, which is both wasteful and
# harder to reason about than N single-purpose containers.

# The image knows how to start itself: migrate, then exec uvicorn on ${PORT}.
#
# An entrypoint script rather than a compound CMD or a platform-specific start
# command. Render passes its dockerCommand through its own shell first, which
# consumed the quoting of a nested sh -c and left the container trying to
# execute the entire string as one program name -- exit 127, not found. Putting
# the logic in a file removes the platform shell from the path entirely, and
# means local, Render, Fly and CI all use an identical start sequence.
CMD ["/app/docker-entrypoint.sh"]
