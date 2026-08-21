# Running locally without Docker

## Current state on this machine — already done

| Step | State |
|---|---|
| `.env` | Configured: PG on **5433**, database **`fleet_telemetry`**, MQTT `broker.emqx.io`, `EMAIL_PROVIDER=console` |
| Databases | `fleet_telemetry` and `fleet_telemetry_test` created |
| Migrations | Applied — 8 tables, all 3 partial indexes present |
| Seed data | Loaded: 2 tenants, 5 users, 5 vehicles, 3 routes |
| API | Verified serving on `http://127.0.0.1:8000` — login, `/auth/me`, fleet snapshot, cross-tenant 404 all confirmed |
| Tests | **463 passing.** The 8 concurrency tests pass, including the drop-the-index control |
| Redis | **Still missing** — 88 tests skipped, live map and email delivery inactive |

Your existing `FleetTelemetryDB` was left untouched: it holds an earlier fleet
project (314 readings, 74 trips) whose `organizations` / `users` / `vehicles` /
`trips` tables collide with this schema. A separate database was created instead.

To start the servers, jump to [Running it](#running-it).

---

## Original notes

Machine-specific notes for this checkout. The generic instructions are in
[README.md](README.md); this file records what differs here.

## What was found on this machine

| Component | State |
|---|---|
| Python venv | **Ready** — `backend/.venv`, all dependencies installed |
| Node modules | **Ready** — `frontend/node_modules` installed |
| PostgreSQL | **18.4 running on port 5433** (not 5432 — the PG 16 install took that slot at some point and PG 18 was bumped). Auth is `scram-sha-256`, so a password is required |
| Redis | **Missing.** No binary, no WSL |
| Mosquitto | **Missing** — so `.env` points MQTT at `broker.emqx.io`, the public broker the brief specifies. Nothing to install |
| `.env` | **Created**, with a generated 86-char `JWT_SECRET` and a unique `MQTT_TOPIC_PREFIX` |

`.env` is git-ignored. The topic prefix matters on a shared public broker: it is
what stops this deployment from reading (or being polluted by) anyone else running
this project against `broker.emqx.io`.

---

## Two one-time setup steps

### 1. Create the database role and databases

This needs your PostgreSQL superuser password, so run it yourself:

```bash
psql -U postgres -h 127.0.0.1 -p 5433 -c 'CREATE DATABASE fleet_telemetry;' -c 'CREATE DATABASE fleet_telemetry_test;'
```

`fleet_test` is separate on purpose: the integration fixtures run
`alembic downgrade base` and `TRUNCATE` every table, so pointing them at the
development database would destroy your seeded demo data.

If you would rather not create a role, change `DATABASE_URL` in `.env` to use
`postgres` and your own password instead.

### 2. Install Redis

Redis carries the live WebSocket fan-out, the alert-email queue, rate limiting and
idempotency. Memurai is a Redis-protocol-compatible Windows service:

```bash
winget install Memurai.MemuraiDeveloper
```

It registers as a service on `localhost:6379`, which is what `.env` already
expects. Verify with:

```bash
redis-cli ping
```

**You can skip this**, and the app will still boot — Redis failures are handled
gracefully by design. What you lose: the live map stops updating (no WebSocket
push), alert emails are never delivered (the alert row stays `PENDING` and is
still visible in the UI), rate limits are not enforced (`fail_open`), and
idempotency keys are unprotected. `/ready` reports `degraded` rather than failing.
Since the live map is a headline feature, installing Redis is worth the one
command.

---

## Running it

Four commands. The first two are one-time; the last two are the servers.

```bash
cd backend && ./.venv/Scripts/python.exe -m alembic upgrade head
```

```bash
cd backend && ./.venv/Scripts/python.exe -m scripts.seed
```

The seeder is idempotent and prints every credential it creates.

**Terminal 1 — API** (also runs the MQTT consumer and email worker in-process,
because `RUN_WORKERS` defaults to true):

```bash
cd backend && ./.venv/Scripts/python.exe -m uvicorn app.main:app --reload --port 8000
```

**Terminal 2 — frontend dev server:**

```bash
cd frontend && npm run dev
```

**Terminal 3 (optional) — the simulated fleet:**

```bash
cd backend && ./.venv/Scripts/python.exe -m simulator.vehicle_simulator --auto-trip
```

To watch a deviation alert fire, add `--deviate NW-TRK-001`. With
`EMAIL_PROVIDER=console` the fully rendered email is printed to the API log.

| | |
|---|---|
| Dashboard | http://localhost:5173 |
| Swagger | http://localhost:8000/docs |
| Readiness | http://localhost:8000/ready |

Log in as `admin@fleet.example.com` / `ChangeMe123!` for the super-admin view, or
`dispatch@northwind.example.com` / `ChangeMe123!` to see a single tenant.

---

## Running the full test suite

The 96 infrastructure-gated tests need both services. Once the databases exist:

```bash
cd backend && TEST_DATABASE_URL=postgresql+asyncpg://postgres:<password>@127.0.0.1:5433/fleet_telemetry_test TEST_REDIS_URL=redis://localhost:6379/15 ./.venv/Scripts/python.exe -m pytest -q
```

Note the port (**5433**) and that `TEST_REDIS_URL` uses database **15** so it
cannot collide with application data.

The unit suite needs nothing:

```bash
cd backend && ./.venv/Scripts/python.exe -m pytest tests/unit -q
```

---

## Troubleshooting

**`connection refused` on 5432** — PostgreSQL 18 is on 5433 here. `.env` is
already set correctly; the mistake is usually in a hand-typed
`TEST_DATABASE_URL`.

**`password authentication failed for user "fleet"`** — step 1 above has not run,
or the role was created with a different password than the one in `.env`.

**MQTT never connects** — `broker.emqx.io` is a public broker on port 1883 and some
networks block it. The API still starts and serves everything except live
telemetry; the log shows the connection failure and paho keeps retrying.

**Port 8000 or 5173 in use** — pass `--port` to uvicorn, and update
`VITE_API_BASE_URL` in `frontend/.env.local` plus `CORS_ALLOW_ORIGINS` in `.env`
to match.
