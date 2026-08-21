# Testing

426 tests in four suites. The split is not cosmetic — each suite exists because there
is a class of claim the others cannot honestly make.

```bash
cd backend

# Pure logic. No infrastructure, about one second. 330 tests.
.venv/bin/pytest tests/unit

# Everything.
docker compose up -d postgres redis
export TEST_DATABASE_URL=postgresql+asyncpg://fleet:fleet@localhost:5432/fleet_test
export TEST_REDIS_URL=redis://localhost:6379/15
.venv/bin/pytest
```

The database-backed suites **skip with an explicit reason** when the services are
absent, and `-ra` is on by default so those skips are visible in the output. A skipped
test that looks like a pass is worse than no test at all.

---

## Why four suites

| Suite | Needs | Answers |
|---|---|---|
| `tests/unit` | Nothing | Is the logic right? |
| `tests/integration` | PostgreSQL, Redis | Do the database and Redis semantics we rely on actually hold? |
| `tests/security` | PostgreSQL, Redis | Can tenant A reach tenant B data through the real HTTP stack? |
| `tests/concurrency` | PostgreSQL | Does the invariant survive genuine races, and *which* mechanism enforces it? |

### `tests/unit` — 330 tests, no fixtures

This is the payoff for `domain/` importing nothing. The trip state machine, the
deviation state machine, the geodesy and the telemetry validator are plain Python, so
these tests need no database, no event loop setup and no fixtures — which is what
makes it affordable to be *exhaustive about branches* rather than sampling the happy
path.

Highlights worth naming:

- **JWT attacks**, not just round-trips: `alg: none`, wrong secret, tampered payload,
  foreign issuer, missing `exp`, and the two forged claim combinations that matter
  most — a `SUPER_ADMIN` carrying an organization (silently narrowed access) and an
  `ORG_USER` with a null organization, which `TenantScope` would read as *all
  organizations*, a full isolation bypass.
- **The deviation scenario from the brief**, executed literally: twelve readings — out,
  far out, back, out again — produce exactly two alerts. Plus a GPS-jitter sequence
  straddling the threshold, which produces one alert instead of eight; the hysteresis
  doing its job.
- **KML security**: XXE, billion-laughs, and a bare DTD. That last one found a real
  gap while these tests were being written — `defusedxml` blocks entities by default
  but permits a `DOCTYPE`, so `forbid_dtd=True` was added to the parser rather than the
  assertion being weakened to match the behaviour.
- **Geodesy against independently-known values**: one degree of latitude is about
  111.2 km; a degree of longitude at 60 degrees north is exactly half its equatorial
  length. Reference values rather than the code own output, so a test cannot agree
  with a bug.
- **Repository/Protocol conformance**, because `typing.Protocol` is structural and
  nothing at runtime notices when a concrete class drifts from the interface a service
  is typed against. It also asserts that no tenant-owned repository exposes a bare
  `get()`, so the anti-pattern the brief warns about cannot be reintroduced quietly.

`TripService` is driven entirely through in-memory fakes — the trip lifecycle, the
most invariant-heavy logic in the system, exercised in milliseconds. The module
docstring states plainly what that *cannot* prove: whether two simultaneous requests
actually collide depends on PostgreSQL, and a fake that raises `IntegrityError` on the
second insert is only asserting that the fake was written that way.

### `tests/integration` — the semantics we depend on

Driven through `TelemetryService.ingest`, the exact function the MQTT worker calls,
rather than a test-only shortcut. Testing a parallel implementation would prove
nothing about the real one.

What genuinely needs the real thing:

- the trip gate depends on `telemetry_readings.trip_id` being `NOT NULL` and on the
  partial index that locates the RUNNING trip;
- idempotency depends on `ON CONFLICT DO NOTHING`, whose entire point is that the
  *database* resolves the race;
- the deviation state machine reads its state from a row guarded by a partial unique
  index;
- roll-ups use `SET x = x + :delta`, so the no-lost-update property is PostgreSQL
  behaviour, not application behaviour;
- the rate limiter is a Lua script whose purpose is server-side atomicity.

That last one is asserted directly: 50 concurrent requests against a limit of 10 must
yield exactly 10 allowances. A non-atomic implementation overshoots there, and
overshoots by more as concurrency rises — precisely when a rate limit matters.

Schema setup runs **Alembic**, not `create_all()`. The invariants these suites exist to
prove live only in the migration, so a suite built on `create_all` would pass happily
while the deployed schema lacked the constraint. It also means the migration itself is
exercised on every run.

### `tests/security` — over real HTTP, on purpose

These go through the HTTP stack rather than calling services directly, because the
authorization dependencies live in the route layer. A service-level test cannot catch
a route that forgot to declare its scope dependency — and that omission is exactly the
bug worth guarding against, since it fails by returning *more* data rather than by
crashing.

Covered: cross-tenant reads, writes, listing, route linking, telemetry, exports and
user administration; the `?organization_id=` parameter as an escalation attempt; super
admin narrowing; and that deactivating a user or an organization invalidates an
already-issued token immediately.

One test is worth calling out. `test_indistinguishable_from_a_missing_vehicle`
asserts that a real-but-foreign id and a nonexistent id return **identical** bodies.
That is the anti-enumeration property expressed as an assertion rather than a comment:
a `403` would confirm the id exists, turning any detail endpoint into an oracle for
another tenant primary keys.

Authentication is performed by calling the real login endpoint rather than minting
tokens, so the login path, the password hash and the claim construction are covered
incidentally by every authenticated test.

### `tests/concurrency` — the one the brief asks for by name

Eight simultaneous start-trip requests, each in its own session and therefore its own
transaction. Exactly one `201`; every loser a clean `DuplicateActiveTripError` (409),
never a leaked `IntegrityError` that would surface as a 500.

The interesting part is the structure, because it answers the
application-check-versus-database-guarantee question rather than just asserting an
outcome:

1. **Through the service** — the production path. One winner, seven clean 409s.
2. **Index alone** — the row lock and the application check removed, driving raw
   inserts with a forced interleaving. Both racers pass the application check, and the
   *database* stops the second write. This is what shows the index is the guarantee and
   the lock only improves the error.
3. **The control** — with the index dropped, the same naive code produces **two active
   trips**. Restored in a `finally` block, and a following test re-asserts the
   invariant so a failed restore fails loudly rather than silently disabling every
   later concurrency test.

Without step 3, steps 1 and 2 would be consistent with "the race never actually
happens". Proving one trip was created is easy; proving *which mechanism* prevents the
second requires removing it and watching the invariant break.

Also covered: a stop racing a start (never two active trips, whichever order wins);
eight concurrent stops (one state change, `ended_at` never moved forward by a
duplicate); and two different vehicles starting concurrently without contending —
that last one would still pass under a coarser organization-wide lock while throughput
quietly collapsed, so it asserts both succeed.

---

## Fixture design notes

**TRUNCATE, not transaction rollback.** Wrapping each test in an outer transaction is
faster, but it makes concurrency tests impossible: two sessions inside one transaction
cannot see each other, which is the precise interaction under test. Fixture
correctness beats fixture speed.

**bcrypt at cost 4 in fixtures, cost 12 in production.** These fixtures create users
on every test, and 250 ms each would dominate the runtime. The production cost factor
is asserted separately in `tests/unit/test_security.py`, where the assertion is about
the hashing itself.

**`clean_database` is deliberately not autouse.** The database fixtures are registered
as a global plugin so all three infrastructure suites share the two-tenant seed. An
autouse fixture that skips on a missing `TEST_DATABASE_URL` would skip the pure-unit
suite along with everything else — which is how a 330-test suite silently stops
running. Instead `db_session` and `session_factory` depend on it, so any test that
touches the database gets a clean one and no test pays for infrastructure it does not
use.

**`asyncio_mode = auto`.** Under `strict`, forgetting `@pytest.mark.asyncio` makes an
async test *pass without running*. A false green is the worst failure mode a test
suite has.

---

## What is not covered

Stated rather than left to be discovered.

- **Frontend tests.** The frontend typechecks under `strict` and builds cleanly, but
  there are no component or end-to-end tests. Playwright over the seeded stack is the
  obvious next step, and this is the largest gap here.
- **The MQTT consumer thread hand-off** is not tested directly. The pipeline is tested
  from `TelemetryPipeline.handle` inward, so the paho callback and the
  `call_soon_threadsafe` boundary are covered only by running the system.
- **The WebSocket manager** has no automated test; its fan-out and slow-consumer
  behaviour was verified by hand. A test using an `httpx` websocket connection against
  the seeded stack is the right addition.
- **The email worker retry loop** is unit-tested through `MockEmailProvider`
  (including simulated transient failures) but never against a real SMTP server.
- **Load testing.** No throughput numbers are claimed. The scale figures in the other
  documents are reasoned estimates rather than measurements, and are labelled as such.
