# Deployment

**Status: not deployed.** The application runs end to end locally via
`docker compose up`. A public deployment needs cloud credentials, a managed
PostgreSQL and Redis, an SMTP account and a domain — none of which are part of this
repository. This document is the recipe, and everything it describes is implemented
in the code; what is missing is an account to run it in.

---

## Configuration for production

Start from [.env.example](../.env.example). `Settings` **refuses to boot** with
`ENVIRONMENT=production` if any of these is wrong, so a misconfiguration is a
startup failure rather than a 3am surprise:

| Must be set | Why the check exists |
|---|---|
| `JWT_SECRET` — 32+ chars, not a placeholder | A placeholder secret is a complete authentication bypass for anyone who has read this repository |
| `CORS_ALLOW_ORIGINS` — exact origins, no wildcard | A wildcard on an API returning customer location data |
| `SMTP_HOST` when `EMAIL_PROVIDER=smtp` | Otherwise the failure appears on the first deviation alert, as a worker exception |
| `DEVIATION_CLEAR_HYSTERESIS_METERS` below the threshold | Otherwise a deviation can never clear and the vehicle stays DEVIATED forever |

```bash
ENVIRONMENT=production
LOG_LEVEL=INFO
LOG_JSON=true

JWT_SECRET=<generate with secrets.token_urlsafe(64)>
JWT_ACCESS_TOKEN_TTL_MINUTES=60

DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/fleet
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=5

REDIS_URL=rediss://:password@host:6380/0

MQTT_BROKER=your-broker.example.com
MQTT_PORT=8883
MQTT_TLS_ENABLED=true
MQTT_USERNAME=fleet-backend
MQTT_PASSWORD=<secret>
MQTT_TOPIC_PREFIX=fleet-prod-<random>

EMAIL_PROVIDER=smtp
SMTP_HOST=smtp.provider.com
SMTP_PORT=587
SMTP_USE_TLS=true
SMTP_USERNAME=<secret>
SMTP_PASSWORD=<secret>
EMAIL_FROM=alerts@yourdomain.com

CORS_ALLOW_ORIGINS=https://fleet.yourdomain.com
RATE_LIMIT_FAIL_MODE=fail_open
```

Secrets belong in the platform secret store, never in an image or a repository. The
`.dockerignore` excludes `.env` so it cannot be baked in by accident.

### Two settings that are genuinely deployment-specific

**`RATE_LIMIT_FAIL_MODE`.** `fail_open` (default) keeps the API serving when Redis is
down, at the cost of an unthrottled login endpoint during the outage. `fail_closed`
returns 503 instead. Availability first is the right default for most products;
choose `fail_closed` if brute-force resistance is a compliance requirement.

**`RUN_WORKERS`.** `true` runs the MQTT consumer and email worker in the API
process — correct for a single replica. Read *Scaling* below before running more than
one API replica.

---

## Migrations

Run as a **separate one-shot step**, never from the application entrypoint. With N
replicas, N concurrent `alembic upgrade` runs race on the `alembic_version` row.

```bash
alembic upgrade head          # deploy step, before the new app version starts
alembic downgrade -1          # roll back one revision
alembic upgrade head --sql    # review the exact SQL first
```

`docker-compose.yml` models this with a `migrate` service that the backend declares
`depends_on: service_completed_successfully`. On Render or Fly it is a release
command; on Kubernetes an init container or a `Job`.

Migrations run with `transaction_per_migration`, so PostgreSQL transactional DDL
means a migration that fails halfway leaves **no** partially-applied schema. That is
the single biggest operational advantage of PostgreSQL for schema changes, and it
would be a waste not to use it.

### Seeding

```bash
python -m scripts.seed --admin-only --force
```

`--admin-only` creates just the super admin. The seeder **refuses to run** against
`ENVIRONMENT=production` without `--force`, and even with it will not create the demo
tenants — a fleet called Northwind Logistics with a documented password is not
something to leave reachable in production.

---

## Reverse proxy requirements

Three of these are not optional.

**1 — Do not log query strings on `/ws/live`.** The JWT is in the query string
because browsers cannot set headers on a WebSocket upgrade. Access logs would
otherwise retain live credentials.

```nginx
location /ws/live {
    proxy_pass http://backend;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;       # long-lived, kept alive by app pings
    access_log off;                 # keeps the token out of the logs
}
```

**2 — Overwrite `X-Forwarded-For`, do not append blindly.** The login rate limit is
keyed by client IP. If that header is forwarded from the client unchanged, an
attacker rotates it and defeats the limit entirely. The proxy must be the only thing
that sets it, and the app runs with `--proxy-headers --forwarded-allow-ips` so it
trusts the proxy rather than the client.

**3 — WebSocket read timeout well above the ping interval.** The client pings every
25 s; a 60 s proxy timeout would disconnect healthy sockets.

---

## Scaling

### More than one API replica — the one thing to change

Set `RUN_WORKERS=false` on the API and run a dedicated worker deployment. Otherwise
every replica subscribes to MQTT and each tries to persist every message. The unique
index on `(trip_id, message_id)` makes that **safe** — no duplicate rows — but it is
N times the work.

Past one worker, use an MQTT **shared subscription**
(`$share/fleet/<prefix>/telemetry/+`) so the broker load-balances across consumers
instead of delivering every message to every one.

### Connection budget

```
replicas × (DB_POOL_SIZE + DB_MAX_OVERFLOW) + workers  <  max_connections
```

At 4 replicas × 15 = 60 connections plus workers, a small managed instance (around
100 connections) is already tight. **PgBouncer in transaction mode** is the answer,
not a bigger pool. Note that it forbids session-level state — one reason tenant scope
is a query predicate rather than a `SET LOCAL` variable.

### What breaks, in the order it breaks

| Load | First bottleneck | Fix |
|---|---|---|
| ~10 k vehicles | Nothing | — |
| ~50 k vehicles | Telemetry write throughput | More worker replicas plus shared subscriptions |
| ~100 M readings | Index maintenance and vacuum | Monthly range partitions on `recorded_at` |
| ~5 k WebSockets | Per-process memory (queues) | More API replicas; no coordination needed |
| Any | Connection count | PgBouncer |

---

## Monitoring

Logs are JSON with a `request_id` on every line, including tracebacks. Signals worth
alerting on, in priority order:

| Signal | Where | Why it matters |
|---|---|---|
| `telemetry ingest queue full` | Consumer logs | **Data is being dropped.** The most important alert here |
| `dropped_messages` rising | `MqttConsumer.health()` | The same, as a metric |
| `mqtt disconnected` with no matching connect | Consumer logs | Ingestion has stopped |
| `alert email delivery failed` with `permanent` | Worker logs | Customers are not being told |
| Alerts stuck `PENDING` | `SELECT count(*) FROM alerts WHERE delivery_status='PENDING' AND created_at < now() - interval '15 minutes'` | The crash-between-commit-and-publish gap |
| `rate limiter degraded` | API logs | Redis is down and limits are not being enforced |
| `/ready` returning `degraded` | Probe | Redis down; the product is partially working |
| p99 `duration_ms` on trip start | Access logs | Lock contention on a vehicle row |

Point the **liveness** probe at `/health` — it touches nothing, so a database blip
cannot restart every replica at once. Point the **readiness** probe at `/ready`, so a
Redis outage removes a replica from rotation without killing it.

The stuck-`PENDING` query is worth a scheduled check: it is the visible symptom of the
one gap the lightweight-outbox pattern leaves (a crash between the commit and the
Redis publish). A sweeper that re-queues those alerts is the natural next step if an
SLA requires closing it.

---

## Backups

- **PostgreSQL is the source of truth**; everything else is reconstructible. Use
  managed point-in-time recovery, and test it by actually restoring.
- **Redis** holds transient state plus the email queue. Losing it costs queued
  emails, whose alert rows remain `PENDING` and visible. AOF is enabled so a restart
  does not lose them.
- **No object storage to back up** — KML geometry lives in PostgreSQL, so a database
  backup is complete.

---

## Worked examples

### Render

```yaml
# render.yaml
services:
  - type: web
    name: fleet-api
    env: docker
    dockerfilePath: ./backend/Dockerfile
    dockerContext: ./backend
    healthCheckPath: /health
    preDeployCommand: alembic upgrade head    # runs once, before the new version
    envVars:
      - key: RUN_WORKERS
        value: "false"                        # workers run separately
      - key: DATABASE_URL
        fromDatabase: { name: fleet-db, property: connectionString }
      - key: REDIS_URL
        fromService: { name: fleet-redis, type: redis, property: connectionString }
      - key: JWT_SECRET
        generateValue: true

  - type: worker
    name: fleet-worker
    env: docker
    dockerfilePath: ./backend/Dockerfile
    dockerContext: ./backend
    dockerCommand: python -m app.workers.run
    envVars:
      - key: RUN_WORKERS
        value: "true"

  - type: web
    name: fleet-frontend
    env: static
    buildCommand: cd frontend && npm ci && npm run build
    staticPublishPath: ./frontend/dist
    routes:
      - { type: rewrite, source: /*, destination: /index.html }   # SPA fallback

databases:
  - name: fleet-db
    postgresMajorVersion: "16"
```

Note `DATABASE_URL` from a managed provider arrives as `postgresql://`. The app needs
the async driver, so either set it explicitly as `postgresql+asyncpg://` or normalise
it at boot.

### Fly.io

```toml
# fly.toml
app = "fleet-telemetry"

[build]
  dockerfile = "backend/Dockerfile"

[deploy]
  release_command = "alembic upgrade head"    # runs once per deploy

[env]
  ENVIRONMENT = "production"
  RUN_WORKERS = "false"

[http_service]
  internal_port = 8000
  force_https = true
  auto_stop_machines = false                  # WebSockets need long-lived machines

[[http_service.checks]]
  path = "/health"
  interval = "15s"
  timeout = "3s"

[processes]
  app    = "uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers"
  worker = "python -m app.workers.run"
```

`auto_stop_machines = false` matters: an idle-stop policy kills long-lived WebSocket
connections, and the dashboard would appear to disconnect for no reason.

### Managed service notes

- **PostgreSQL 13+** for `gen_random_uuid()` in core. The migration installs
  `pgcrypto` anyway, so 12 works too.
- **Redis with AOF** (or the provider durability equivalent) for the email stream.
- **MQTT**: HiveMQ Cloud or EMQX Cloud with TLS and credentials.
  `broker.emqx.io` is fine for a demo and unacceptable for production — it is public
  and unauthenticated, so anyone can read fleet positions and publish forged
  telemetry. The application validates every payload and resolves the tenant from
  PostgreSQL regardless, but that is defence in depth, not a substitute for broker
  auth.
- **SMTP**: any provider. Set SPF and DKIM, or deviation alerts will land in spam —
  which is indistinguishable from the feature not working.
