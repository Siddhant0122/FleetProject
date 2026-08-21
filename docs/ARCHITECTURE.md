# Architecture

## System overview

```mermaid
flowchart TB
    subgraph devices["Devices"]
        SIM["Vehicle simulator<br/>3+ vehicles"]
    end

    subgraph broker["MQTT broker"]
        MQTT["mosquitto / broker.emqx.io<br/>topic: prefix/telemetry/{vehicle_uuid}"]
    end

    subgraph backend["Backend process"]
        CONSUMER["MQTT consumer<br/><i>network thread</i>"]
        QUEUE["bounded asyncio.Queue<br/>10 000 · drop-oldest"]
        PROC["Telemetry processors<br/>N async tasks"]
        API["FastAPI routes<br/>REST"]
        WSMGR["WebSocket manager<br/>1 subscription per tenant"]
        EMAILW["Email worker<br/>stream consumer"]
    end

    subgraph stores["Stores"]
        PG[("PostgreSQL<br/><b>source of truth</b>")]
        REDIS[("Redis<br/>pub/sub · streams<br/>rate limit · idempotency")]
    end

    subgraph clients["Clients"]
        UI["React dashboard"]
    end

    SMTP["SMTP provider"]

    SIM -->|"publish QoS 1"| MQTT
    MQTT -->|"on_message"| CONSUMER
    CONSUMER -->|"call_soon_threadsafe"| QUEUE
    QUEUE --> PROC
    PROC -->|"1 · one transaction"| PG
    PROC -->|"2 · after commit"| REDIS
    REDIS -->|"pub/sub fan-out"| WSMGR
    WSMGR -->|"per-socket queue"| UI
    UI -->|"HTTPS + JWT"| API
    API --> PG
    API --> REDIS
    REDIS -->|"stream + consumer group"| EMAILW
    EMAILW --> SMTP
    EMAILW -->|"delivery status"| PG

    classDef store fill:#1f2937,stroke:#111827,color:#fff
    class PG,REDIS store
```

The single most important property of this diagram: **the write path and the
delivery path are separate, and they meet only at PostgreSQL and Redis.** A
browser is never in the ingestion path, so no dashboard — however slow, however
many — can affect whether telemetry is persisted.

---

## Layers, and what each one is not allowed to do

```
   ┌───────────────────────────────────────────────────────────────┐
   │  api/          routes · dependencies · middleware · errors    │
   │                may not contain business rules                 │
   ├───────────────────────────────────────────────────────────────┤
   │  services/     business operations, transaction *contents*    │
   │                may not commit, may not raise HTTPException    │
   ├───────────────────────────────────────────────────────────────┤
   │  repositories/ data access; tenant reads require TenantScope  │
   │                may not commit, may not decide 404 vs 403      │
   ├───────────────────────────────────────────────────────────────┤
   │  models/       tables, constraints, indexes                   │
   ├───────────────────────────────────────────────────────────────┤
   │  domain/       pure rules — no ORM, no framework, no I/O       │
   │                may not import anything above it               │
   └───────────────────────────────────────────────────────────────┘
```

Each of those prohibitions is load-bearing:

**`domain/` imports nothing.** The trip state machine, the deviation state
machine, the geodesy and the telemetry validator are plain Python. That is why
`tests/unit` runs 330 tests in under a second with no fixtures — and why those
tests can be exhaustive about branches rather than sampling the happy path.

**Services never commit.** The transaction boundary belongs to the caller
(`core/database.py`). If a service could commit, a route performing two service
calls could leave the database half-updated when the second one failed. Centralising
the boundary makes atomicity structural rather than something each author has to
remember.

**Repositories never decide status codes.** Whether a missing row is a `404` or a
legitimate empty result is a business decision. A repository that raised
`HTTPException` could not be reused by the MQTT worker or the seed script.

**Services never raise `HTTPException`.** They raise domain errors
(`DuplicateActiveTripError`, `TenantAccessError`), and one translation layer maps
them to HTTP. Three consequences: services are reusable outside HTTP, status codes
live in one place, and internal details cannot leak because the leak-prone cases
are handled deliberately in `api/error_handlers.py`.

---

## Tenant isolation

The mechanism is one value object, `TenantScope`, and the reason it exists is that
the obvious alternative degrades:

> The obvious implementation is `WHERE organization_id = current_user.org` in
> every query. It works right up until someone adds an endpoint and forgets — and
> **no test fails**, because the endpoint returns *more* data rather than less.

So isolation is a parameter you cannot avoid supplying:

```python
# Does not exist. There is no unscoped single-row read for a tenant-owned entity.
vehicle = await repo.get(vehicle_id)

# The only way to read one vehicle.
vehicle = await repo.get_in_scope(vehicle_id, scope)
```

`tests/unit/test_repository_conformance.py` asserts that `VehicleRepository` and
`TripRepository` expose no bare `get()`, so the anti-pattern cannot be
reintroduced silently.

Scope flows one way only:

```
JWT "org" claim ──▶ Principal ──▶ TenantScope.from_principal()
                                        │
                    ?organization_id ───┤ narrow_to()   ← can only NARROW
                                        │                 (raises for a
                                        ▼                  foreign org)
                                 scope.apply(stmt, col)
```

A normal user supplying `?organization_id=<someone else>` gets `404`. A super
admin supplying it narrows their unrestricted scope to that tenant. Same code
path, no branch to get wrong.

**Why 404 and not 403.** Answering `403` confirms the resource id exists, which
turns any detail endpoint into an id-enumeration oracle. `TenantAccessError`
carries status 404 and the same message as a genuinely missing row;
`tests/security` asserts the two responses are indistinguishable.

**Three tiers of defence**, because this is the one boundary where a mistake means
disclosing another customer data:

1. `TenantScope` on every repository read.
2. `organization_id` denormalised onto `trips`, `telemetry_readings` and `alerts`,
   so every tenant predicate is single-table — no join to forget.
3. Re-assertion after locking reads (`scope.require_allows`), where the predicate
   could not be in the `WHERE` clause because a non-matching predicate would
   leave the row unlocked.

---

## The ingestion path, step by step

```mermaid
sequenceDiagram
    autonumber
    participant D as Device
    participant B as Broker
    participant C as Consumer thread
    participant Q as Bounded queue
    participant P as Processor task
    participant PG as PostgreSQL
    participant R as Redis
    participant W as Dashboard

    D->>B: publish telemetry (QoS 1)
    B->>C: on_message
    C->>Q: call_soon_threadsafe(enqueue)
    Note over C,Q: the network thread does NO database work
    Q->>P: dequeue

    rect rgb(240,244,248)
    Note over P,PG: ONE transaction
    P->>PG: resolve vehicle (derives organization_id)
    P->>PG: resolve RUNNING trip  ← the trip gate
    P->>PG: evaluate deviation vs planned route
    P->>PG: INSERT reading ON CONFLICT DO NOTHING
    P->>PG: UPDATE trip roll-ups (SET x = x + delta)
    P->>PG: UPDATE vehicle presence (guarded by last_seen_at <)
    P->>PG: INSERT deviation episode / alert (if the edge was crossed)
    PG-->>P: COMMIT
    end

    P->>R: PUBLISH telemetry:org:{id}
    P->>R: XADD email stream (only if an alert opened)
    R->>W: live event
```

Three orderings in that sequence are deliberate and each prevents a specific bug.

**Deviation is evaluated before the insert**, so the computed distance can be
stored on the reading row itself. The history view then colours the trail by
deviation without re-running geometry per point.

**Persist, then publish.** A crash between them loses one live update — the next
reading, ~2 s later, corrects the map — and loses nothing durable. The reverse
order would let a dashboard display a reading that a rollback then erased.

**Email is enqueued only after commit.** Enqueueing inside the transaction means
a rollback can still send a customer an email about a deviation the database does
not contain. Getting that backwards is worse than a missed email, which at least
leaves the alert row visibly `PENDING`.

### Failure handling, per class

| Outcome | Meaning | Action |
|---|---|---|
| `STORED` | Persisted | Publish live event, maybe queue email |
| `DUPLICATE` | MQTT redelivery — working as specified | Success; **no** roll-up, **no** re-alert |
| `NO_ACTIVE_TRIP` | Between trips. Expected traffic | Count at DEBUG; presence still updated |
| `UNKNOWN_VEHICLE` | Unknown id on a public broker | Count and drop |
| `INVALID` | Malformed or physically impossible | Permanent failure — drop, never retry |
| exception | Bug or infrastructure failure | Log with traceback, drop the message, keep the consumer alive |

Dropping on an unexpected exception rather than retrying is a considered choice:
telemetry is a continuous stream, so the next reading is 2 seconds away. A retry
loop against a database that is already struggling makes an incident worse.

### Backpressure, not rate limiting

`MQTT_INGEST_QUEUE_SIZE` (10 000) caps in-flight messages. On overflow the
**oldest** is discarded and the drop is counted and logged.

- *Bounded* — an unbounded queue turns a database slowdown into an OOM kill, which
  is strictly worse than losing telemetry.
- *Drop oldest* — for a position stream the newest reading is the valuable one.
  Dropping the newest would mean a permanently stale live map during a backlog.
- *Loud* — the drop counter is the signal that a deployment needs more processors
  or a faster database.

Telemetry is deliberately **not** subject to the user-facing rate limits. A fleet
of 100 000 devices publishing every 2 s is normal traffic, and a user-shaped limit
would reject legitimate data.

### Why concurrent processors are safe

`MQTT_PROCESSOR_CONCURRENCY` can be raised without introducing a correctness
question, because every ordering-sensitive operation is protected in the database
rather than by processing order:

| Hazard | Protection |
|---|---|
| Duplicate reading | `UNIQUE (trip_id, message_id)` + `ON CONFLICT DO NOTHING` |
| Out-of-order presence | `UPDATE ... WHERE last_seen_at < :seen_at` |
| Out-of-order distance | non-positive elapsed contributes zero |
| Lost roll-up increment | `SET x = x + :delta` in SQL, never read-modify-write |
| Two deviation episodes | partial unique index on `trip_id WHERE resolved_at IS NULL` |

---

## Live delivery

```
Telemetry processor ──PUBLISH──▶ Redis channel telemetry:org:{id}
                                          │
                              ┌───────────┴───────────┐
                              ▼                       ▼
                     API replica 1            API replica 2
                     ChannelGroup             ChannelGroup
                   (1 subscription)         (1 subscription)
                      │        │                    │
                  queue(200) queue(200)          queue(200)
                      ▼        ▼                    ▼
                   socket   socket               socket
```

**One Redis subscription per tenant per process, not per socket.** 500 dashboards
on one tenant would otherwise be 500 subscriptions and 500 copies of every
message. The first subscriber for a tenant opens the subscription and starts one
pump task; later ones join; the last to leave closes it. A leaked subscription is
a leaked Redis connection, and with dashboards connecting all day the pool
exhausts long before anything else complains — hence the explicit teardown in a
`finally` block.

**One bounded queue per socket.** The tenant pump only ever calls `put_nowait`; it
never awaits a socket write. A client on hotel wifi slows only itself, and when
its queue fills the *oldest* message is dropped. That is right for live positions:
every telemetry event is a full state snapshot for that vehicle rather than a
delta, so a client that skips ahead still converges.

**Horizontal scaling needs no coordination.** Redis pub/sub delivers to every
subscribed process, so a client on replica 3 receives events published by
replica 1. No sticky sessions, no inter-process bookkeeping.

**Two tenant checks.** The channel name is derived from the `organization_id` the
processor resolved from the database, and a socket only ever subscribes to its own
tenant channel — so isolation is structural. The manager then re-verifies the
event tenant against the socket tenant before writing. Redundant for an
exact-channel group; necessary for a super-admin pattern subscription, which
legitimately carries several tenants.

---

## Redis: four jobs, two primitives

The primitive is chosen per durability requirement rather than by habit.

| Job | Primitive | If Redis dies |
|---|---|---|
| Live telemetry fan-out | Pub/Sub | Live map stops updating. Ingestion and persistence continue; history is intact |
| Alert email queue | Stream + consumer group | Emails pause, then resume. Nothing lost |
| Rate limiting | Sorted set + Lua | Per `RATE_LIMIT_FAIL_MODE` |
| Idempotency, dedup, alert cooldown | String with TTL | Duplicate work becomes possible; database constraints still prevent corruption |

**Pub/Sub for live positions.** They are at-most-once *by nature*: a dashboard
that missed the position from 3 seconds ago does not want it, it wants the current
one. Pub/Sub is O(1) fan-out with no retention and no consumer bookkeeping, and
the authoritative copy is already in PostgreSQL.

**Streams for alert emails.** Losing one is a product failure. A stream with a
consumer group gives durability (pending until `XACK`), shared consumption across
workers with no coordination, and recovery of a dead worker backlog via
`XAUTOCLAIM`.

Same Redis, two primitives, and the contrast is the point.

---

## Background work

| Work | Mechanism | Why |
|---|---|---|
| Alert email delivery | Redis stream + worker | Durable. SMTP is a multi-second network call that must never be in the ingestion path |
| Telemetry processing | Bounded queue + N async tasks | Decouples the broker from database latency |
| Live event publish (after a trip start/stop) | FastAPI `BackgroundTasks` | Loss-tolerant, and it runs *after* the response, therefore after the commit |
| Idempotency record | FastAPI `BackgroundTasks` | Must be written after commit; see below |
| CSV generation | Streaming response | Not deferred — the user is waiting. Bounded memory instead |

`BackgroundTasks` is used deliberately narrowly. It runs in the same process after
the response, so a deploy or crash in between silently drops the work — fine for a
live-map event, unacceptable for an email. The one place it is load-bearing is
idempotency: dependency teardown (the commit) happens before the response is sent,
and background tasks run after, which is exactly the ordering needed so a stored
`201` can never describe a transaction that rolled back.

---

## Observability

Structured JSON logs with a `ContextVar`-based correlation context, so every line
emitted while handling a request carries the same `request_id` — including
tracebacks from deep inside a service.

```json
{"timestamp":"2026-03-01T12:00:00.123Z","level":"INFO","logger":"app.access",
 "message":"request completed","request_id":"a1b2c3","user_id":"...",
 "organization_id":"...","role":"ORG_USER","http_method":"POST",
 "http_path":"/api/v1/vehicles/.../trips/start","http_status":201,
 "duration_ms":18.4,"client_ip":"203.0.113.9"}
```

`ContextVar` is the correct primitive here: each asyncio task inherits a copy at
creation, so one telemetry processor never sees another `vehicle_id`.

Telemetry processing logs `vehicle_id`, `trip_id`, `organization_id`,
`message_id` and the outcome. The `request_id` is returned in the
`X-Request-ID` header and in every error body, so a user report becomes one grep.

Health endpoints are split on purpose: `/health` is liveness and touches nothing,
because a dependency check there would make a database blip restart every replica
at once. `/ready` checks PostgreSQL and Redis, and reports `degraded` rather than
unavailable when only Redis is down — the product still serves auth, history and
every REST read without it.
