#!/bin/sh
# Container entrypoint: migrate, then serve.
#
# Why a script instead of a compound command in render.yaml
# --------------------------------------------------------
# Render passes its dockerCommand through its own shell before the container
# sees it. A value like
#
#     sh -c "alembic upgrade head && exec uvicorn ..."
#
# therefore loses its quoting on the way through, and the container ends up
# trying to execute the entire string as a single program name:
#
#     sh: 1: alembic upgrade head && exec uvicorn ... : not found
#
# which exits 127. Putting the logic in a file removes the platform's shell from
# the path entirely: the image knows how to start itself, and every platform
# just runs one executable. The same start sequence then applies locally, on
# Render, on Fly and in CI, instead of each one restating it slightly
# differently.
set -eu

# ---------------------------------------------------------------------------
# Migrations
#
# Set RUN_MIGRATIONS=false on any replica that must NOT migrate. That matters as
# soon as there is more than one: N replicas racing "alembic upgrade" contend on
# the alembic_version row. Migrate from exactly one place - a release command, a
# one-off job, or a single designated replica.
# ---------------------------------------------------------------------------
if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
    echo "[entrypoint] applying database migrations"
    alembic upgrade head
else
    echo "[entrypoint] RUN_MIGRATIONS=false, skipping migrations"
fi

# ---------------------------------------------------------------------------
# Proxy trust
#
# Passed through the environment rather than as --forwarded-allow-ips '*'.
#
# A bare asterisk on a command line is fragile: it is one missing pair of quotes
# away from being glob-expanded into a directory listing, and that is exactly
# what happened while testing this script - uvicorn received every filename in
# the working directory as a positional argument and refused to start. Uvicorn
# reads FORWARDED_ALLOW_IPS as the default for that flag, so keeping the value
# out of argv removes the failure mode on every platform.
#
# The value trusts any proxy, which is correct here because the container is
# only reachable through the platform load balancer. Do NOT use it if the
# container is directly reachable: a client could then forge X-Forwarded-For and
# defeat the per-IP login rate limit.
# ---------------------------------------------------------------------------
FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"
export FORWARDED_ALLOW_IPS

# ---------------------------------------------------------------------------
# Serve
#
# ${PORT:-8000}: Render, Fly, Heroku and Cloud Run all assign the port through
# the environment. A hardcoded port means the platform health check hits a
# closed socket and the deploy fails with nothing useful in the log.
#
# "exec" so uvicorn replaces this shell and becomes PID 1. Without it the shell
# stays PID 1, swallows SIGTERM, and the container is SIGKILLed after the grace
# period - losing the in-flight telemetry queue drain the MQTT consumer performs
# on shutdown.
# ---------------------------------------------------------------------------
echo "[entrypoint] starting uvicorn on port ${PORT:-8000}"
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers
