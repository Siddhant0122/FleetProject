# Fleet Telemetry Platform

A multi-tenant fleet telemetry system: MQTT ingestion, live WebSocket dashboard,
route-deviation alerting with email, and historical telemetry with CSV export.

**FastAPI · PostgreSQL · Redis · MQTT · React + TypeScript · Docker**

---

## Contents

| Document | What is in it |
|---|---|
| This file | Quick start, credentials, project layout, how to verify each feature |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | System diagram, why each boundary exists, request and ingestion flows |
| [docs/DATABASE.md](docs/DATABASE.md) | ER diagram, every constraint and index with its rationale |
| [docs/API.md](docs/API.md) | Endpoint reference, error envelope, pagination, idempotency, WebSocket protocol |
| [docs/DESIGN_DECISIONS.md](docs/DESIGN_DECISIONS.md) | Each major choice: problem, decision, alternative, trade-off, behaviour at 10x/100x |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Production configuration, migrations, scaling, monitoring |
| [docs/TESTING.md](docs/TESTING.md) | What each suite proves and how to run the infrastructure-backed ones |

---

## Quick start

```bash
cp .env.example .env
```

Generate a real JWT secret — the shipped default is a placeholder and production
refuses to boot with it:

```bash
python -c "import secrets; print('JWT_SECRET=' + secrets.token_urlsafe(64))"
```

Paste that into `.env`, then:

```bash
docker compose up --build
```

That starts PostgreSQL, Redis, mosquitto (MQTT), the API and the frontend, running
the database migrations first as a separate one-shot service.

Seed demo data and start the simulated fleet:

```bash
docker compose exec backend python -m scripts.seed
docker compose --profile simulator up -d simulator
```

| Service | URL |
|---|---|
| Dashboard | <http://localhost:5173> |
| API docs (Swagger) | <http://localhost:8000/docs> |
| Liveness / readiness | <http://localhost:8000/health> · <http://localhost:8000/ready> |

### Seeded accounts

`scripts/seed.py` prints these on completion. Passwords come from
`SEED_SUPER_ADMIN_PASSWORD` and `SEED_DEMO_USER_PASSWORD` in `.env`.

| Role | Email | Sees |
|---|---|---|
| `SUPER_ADMIN` | `admin@fleet.example.com` | Every organization, with an org selector |
| `ORG_ADMIN` | `admin@northwind.example.com` | Northwind Logistics only |
| `ORG_USER` | `dispatch@northwind.example.com` | Northwind Logistics only |
| `ORG_ADMIN` | `admin@meridian.example.com` | Meridian Cold Chain only |
| `ORG_USER` | `driver@meridian.example.com` | Meridian Cold Chain only |

Two tenants exist so **tenant isolation is demonstrable by using the product**,
not only by reading the tests: sign in as Meridian and the Northwind vehicles are
simply not there — no filtering, no empty rows, they do not exist as far as that
session is concerned.

### Running without Docker

```bash
cd backend
python -m venv .venv && .venv/bin/pip install -r requirements.txt
# Requires PostgreSQL and Redis reachable at the URLs in .env
.venv/bin/alembic upgrade head
.venv/bin/python -m scripts.seed
.venv/bin/uvicorn app.main:app --reload
```

```bash
cd frontend && npm install && npm run dev
```

---

## Verifying each feature

Ordered so each step builds on the last. Everything below is observable in the
running system, not only in tests.

**1 — Tenant isolation.** Sign in as `dispatch@northwind.example.com` and note a
vehicle id from the URL. Sign in as `driver@meridian.example.com` and open
`/vehicles/<that-id>`. You get a not-found state, and the API returns `404` — not
`403`. Deliberate: a `403` confirms the id exists, which lets one tenant
enumerate another set of primary keys by probing.

**2 — The trip gate.** With the simulator running, stop a trip from the vehicle
list. The simulator goes quiet within ~5 s and the telemetry count stops rising.
Nothing is written between trips: `telemetry_readings.trip_id` is `NOT NULL`, so
telemetry outside a trip has no representation in the schema at all.

**3 — Concurrency.** Press *Start trip* twice quickly, or fire five simultaneous
requests:

```bash
TOKEN=$(curl -s localhost:8000/api/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"dispatch@northwind.example.com","password":"ChangeMe123!"}' \
  | python -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

for i in 1 2 3 4 5; do
  curl -s -o /dev/null -w '%{http_code}\n' -X POST \
    "localhost:8000/api/v1/vehicles/$VEHICLE_ID/trips/start" \
    -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{}' &
done; wait
```

One `201`, the rest `409 duplicate_active_trip`. Never two active trips.

**4 — Live updates.** Open the dashboard map. Markers move with no polling — check
devtools for a single WebSocket and no repeating XHR. Kill the backend and the
connection indicator shows reconnecting with backoff; restart it and the map
resumes on its own.

**5 — Route deviation and email.** Run the simulator forcing a vehicle off route:

```bash
docker compose exec backend python -m simulator.vehicle_simulator \
  --api http://backend:8000 --auto-trip --deviate NW-TRK-001
```

Within a minute an alert appears in the Alerts view. With the default
`EMAIL_PROVIDER=console` the fully rendered email is in
`docker compose logs backend`; set `EMAIL_PROVIDER=smtp` plus SMTP credentials for
real delivery. Keep watching: the vehicle stays off route and **no further alerts
arrive** — alerts fire on the transition, not per reading.

**6 — CSV export.** Open a trip and export it. The response streams (keyset
pagination, one batch in memory regardless of trip length) and ends with a
completion marker, so a truncated download is detectable rather than silently
short.

---

## Project layout

```
backend/
├── app/
│   ├── core/           config, database, redis, security, logging, exceptions
│   ├── domain/         pure business rules — no framework, no ORM, no I/O
│   ├── models/         SQLAlchemy ORM: tables, constraints, indexes
│   ├── schemas/        Pydantic request/response DTOs
│   ├── repositories/   data access; every tenant read takes a TenantScope
│   ├── services/       business operations and transaction contents
│   ├── api/            routes, dependencies, middleware, error handling
│   ├── workers/        MQTT consumer, telemetry processor, email worker
│   └── websocket/      handshake auth, connection manager, /ws/live
├── migrations/         Alembic — the authoritative schema definition
├── simulator/          device simulator (3+ vehicles over MQTT)
├── scripts/seed.py     idempotent demo data
└── tests/              unit · integration · security · concurrency

frontend/src/
├── api/ types/ hooks/ components/ features/ pages/ services/ utils/

infra/                  mosquitto and postgres init configuration
```

`domain/` imports nothing from `models/`, `api/` or any third-party library, and
that constraint is what keeps the core logic testable without fixtures: the trip
state machine, the deviation state machine, the geodesy and the telemetry
validator are all exercised with no database and no event loop.

---

## Testing

```bash
cd backend

# Pure logic — no infrastructure needed, runs in about a second.
.venv/bin/pytest tests/unit

# Everything, including the suites that need PostgreSQL and Redis.
docker compose up -d postgres redis
export TEST_DATABASE_URL=postgresql+asyncpg://fleet:fleet@localhost:5432/fleet_test
export TEST_REDIS_URL=redis://localhost:6379/15
.venv/bin/pytest
```

426 tests. The database-backed suites **skip with an explicit reason** when the
services are absent rather than silently passing — a skipped test that looks like
a pass is worse than no test.

| Suite | Proves |
|---|---|
| `tests/unit` | Trip and deviation state machines, geodesy, telemetry validation, JWT attacks (alg-none, tampering, forged claims), tenant scope, KML parsing including XXE and billion-laughs, rate-limit policy parsing, repository/Protocol conformance |
| `tests/integration` | Trip gate, MQTT redelivery idempotency, roll-up accuracy, deviation episodes, alert deduplication, sliding-window atomicity under 50 concurrent requests |
| `tests/security` | Organization A reaching for organization B data across vehicles, trips, telemetry, routes, exports and users; immediate effect of deactivating a user or a tenant |
| `tests/concurrency` | Exactly one active trip under 8 simultaneous starts — **and** that the partial unique index is what guarantees it, by dropping the index and showing the corruption appear |

That last row is the one worth highlighting. Proving "one trip was created" is
easy; proving *which mechanism* prevents the second one requires removing the
mechanism and watching the invariant break. See
[docs/TESTING.md](docs/TESTING.md).

---

## Configuration

Everything is environment-driven — see [.env.example](.env.example), which
documents every variable. No credential is hardcoded anywhere, and `.env` is
git-ignored.

Notable knobs:

| Variable | Default | Why it matters |
|---|---|---|
| `DEVIATION_THRESHOLD_METERS` | `150` | Corridor half-width before a vehicle counts as off route |
| `DEVIATION_CLEAR_HYSTERESIS_METERS` | `100` | Must return within 50 m to clear; the gap is what stops GPS jitter flapping the state |
| `DEVIATION_ALERT_COOLDOWN_SECONDS` | `900` | Second dedup layer, for a vehicle weaving across the boundary |
| `VEHICLE_OFFLINE_THRESHOLD_SECONDS` | `60` | ~30 missed 2-second heartbeats; past any single dropped packet or redeploy |
| `RATE_LIMIT_FAIL_MODE` | `fail_open` | What happens to traffic when Redis is down — availability first by default |
| `MQTT_INGEST_QUEUE_SIZE` | `10000` | Bounded hand-off queue; on overflow the oldest reading is dropped and counted |
| `RUN_WORKERS` | `true` | Whether this process also runs the MQTT consumer and email worker |

`Settings` validates all of it at import time, so a malformed rate-limit spec or a
placeholder JWT secret in production **stops the process from starting** rather
than failing later on the first request that happens to need it.

---

## Deployment status — please read

The application is complete and runs end to end locally via `docker compose up`.
**It is not deployed to a public URL.** That needs cloud credentials, a managed
PostgreSQL and Redis, an SMTP account and a domain — none of which are part of
this repository, and none of which I can provision from here.

[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) has the full production recipe: managed
service configuration, the migration strategy, exactly what to change to run more
than one replica, monitoring signals worth alerting on, and worked
`render.yaml` / `fly.toml` examples. Everything it describes is implemented in the
code — what is missing is an account to run it in.

I would rather say that plainly than imply a deployment that does not exist.

---

## Known limitations

Stated rather than left to be discovered:

- **Workers share the API process by default.** Correct and simpler for one
  replica. Past one, set `RUN_WORKERS=false` on the API and run a dedicated
  worker deployment — otherwise every replica subscribes to MQTT and each tries
  to persist every message. The unique index makes that *safe* but not efficient.
- **No refresh tokens.** Access tokens live 60 minutes and the user re-logs in.
  Refresh-token rotation is the right next step; it was not worth the added
  surface here.
- **No PostGIS.** Point-to-polyline distance is computed in Python (see
  `domain/routes/geometry.py`), which is exact and fast at these route sizes. The
  upgrade path is additive and documented.
- **Vehicle-offline alerts are modelled but not scheduled.** `AlertType` includes
  `VEHICLE_OFFLINE` and presence is already derived; raising it needs a periodic
  sweeper, which is noted in the deployment doc rather than half-built.
- **The simulator polls trip state** every 5 s instead of receiving MQTT commands.
  The command topic exists in config; polling keeps a dev tool simple, and the
  authoritative gate is server-side regardless.
