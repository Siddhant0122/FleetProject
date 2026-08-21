# Design decisions

Each entry answers the same five questions: what problem it solves, why this
design, what was considered instead, what it costs, and what changes at 10x/100x.

Where a decision has a real downside, the downside is stated. A document that
presents every choice as unambiguously correct is not a design document.

---

## 1 · Transaction boundaries

**Problem.** Multi-step operations must be all-or-nothing. Starting a trip touches
three tables and must not leave a phantom trip blocking a vehicle forever.
Ingesting one telemetry reading touches five tables, and committing the insert
without the roll-ups would make the trip counters permanently wrong — there is no
reconciliation job, and adding one would be a worse design than making the write
atomic.

**Decision.** **One request equals one transaction**, and the boundary is owned by
`core/database.py`, not by services. Repositories only `add`/`flush`/`select`;
services express invariants and assume they run inside a transaction; the outermost
caller (an HTTP dependency, an MQTT processor, a worker tick) commits.

**Alternatives.** (a) Services commit their own work — rejected: a route calling
two services could leave the database half-updated when the second failed, and
every future author has to remember not to. (b) A `@transactional` decorator —
rejected: it hides the boundary at the point where it most needs to be visible, and
nests confusingly. (c) `SERIALIZABLE` with retry as the primary mechanism —
rejected: it makes correctness depend on a retry loop, whereas a unique index holds
regardless of isolation level, replica count or retry logic.

**Trade-off.** A long request holds a connection and a transaction for its whole
duration. The real cost is the CSV export, which streams for potentially minutes.
Mitigated by keyset pagination keeping each statement short and a 10/minute/user
limit. If exports grew heavier the fix is to generate them out-of-band into object
storage, not to weaken the boundary.

**At scale.** Unchanged in shape. What changes is connection accounting:
`replicas × (pool + overflow)` must stay under `max_connections`, and past a handful
of replicas that means PgBouncer in transaction mode. Notably, transaction pooling
forbids session-level state — one reason tenant scope is a query predicate rather
than a `SET LOCAL` variable.

---

## 2 · Concurrency control for one-active-trip-per-vehicle

**Problem.** Two simultaneous start-trip requests for one vehicle must not both
succeed. This is the invariant most likely to be violated in practice — a
double-clicked button is enough.

**Decision.** Both mechanisms, with distinct jobs.

1. **`SELECT ... FOR UPDATE` on the vehicle row** serialises concurrent starts for
   that vehicle. The vehicle row is the natural mutex for anything scoped to that
   vehicle, and — critically — it always exists.
2. **A partial unique index** `trips(vehicle_id) WHERE status='RUNNING'` is the
   guarantee. The resulting `IntegrityError` is translated to
   `DuplicateActiveTripError` (409).

The lock is an optimisation for *error quality*: the loser waits, observes the
winner committed trip, and receives a clean already-running response instead of
racing to the index. The index is what makes the invariant true.

**Alternatives.** (a) Application check only — insufficient, and the reason is
worth being precise about: under `READ COMMITTED` both transactions run the
`SELECT`, both see nothing, both insert. `SELECT ... FOR UPDATE` on `trips` does
not help either, because **you cannot lock rows that do not exist yet**.
(b) Advisory lock keyed by vehicle — works, but the lock lives outside the schema,
so nothing stops a future code path from skipping it. (c) `SERIALIZABLE` — correct,
but converts the problem into retry-loop management for every caller.

**Trade-off.** Two mechanisms is more code than one. The lock also means a
concurrent start *waits* rather than failing fast, which is a latency spike if a
slow transaction is ahead of it. Judged worth it because already-running is a much
better answer for a client than an opaque constraint violation.

**Verification.** `tests/concurrency/` proves it three ways: 8 simultaneous starts
yield exactly one 201; naive check-then-insert with no lock still cannot double
insert; and — the one that establishes causation — **dropping the index makes the
corruption appear**. Proving one trip was created is easy; proving *which*
mechanism prevents the second requires removing it.

**At scale.** Unchanged. That is precisely why the guarantee is in the database: it
holds identically at 1 replica and at 50.

---

## 3 · Tenant isolation

**Problem.** One tenant must never see another data — across every resource, every
endpoint, and every endpoint added in future.

**Decision.** A `TenantScope` value object that must be supplied in order to read
data. There is deliberately **no** unscoped single-row read for a tenant-owned
entity: `repo.get(vehicle_id)` does not exist to be called.

**Why not per-route checks.** They work until someone adds an endpoint and
forgets — and then **no test fails**, because the endpoint returns *more* data
rather than less. Isolation implemented by convention degrades monotonically as a
codebase grows. Making scope a required parameter converts a discipline problem
into a type problem.

**Alternatives.** (a) `WHERE organization_id = ...` per query — the above.
(b) PostgreSQL Row-Level Security with `SET LOCAL app.current_org` — a genuinely
stronger guarantee, since it holds even for a hand-written query. Not chosen
because it needs session state that PgBouncer transaction pooling forbids, and
because the policy would then live in migrations, split from the code that reasons
about it. **It is the right next step**, and it layers underneath without changing
a line of service code. (c) Database-per-tenant — real isolation, but 1 000 tenants
means 1 000 migration targets and no cross-tenant admin view.

**Trade-off.** Every repository signature carries a `TenantScope`, which is
verbose. And `TenantScope.all_organizations()` exists, so a bug *could* construct
it — mitigated by that being a single greppable, test-covered call reachable only
from a super-admin principal.

**404 not 403.** Answering 403 confirms the id exists, turning any detail endpoint
into an enumeration oracle. `tests/security` asserts that a foreign id and a
nonexistent id return indistinguishable bodies.

**At scale.** Add RLS as a second layer. At 1 000 tenants with compliance
requirements, consider schema-per-tenant for the largest customers while keeping
this model for the long tail.

---

## 4 · Redis Pub/Sub versus Streams

**Problem.** Two delivery jobs with opposite durability requirements: live vehicle
positions, and alert emails.

**Decision.** Both, chosen per requirement. **Pub/Sub for live telemetry**,
**Streams with a consumer group for alert emails**.

**Why.** Live positions are at-most-once *by nature*: a dashboard that missed the
position from 3 seconds ago does not want it, it wants the current one. Pub/Sub is
O(1) fan-out with no retention and no consumer bookkeeping, and the authoritative
copy is already in PostgreSQL. Alert emails are the opposite — losing one means a
customer is not told their truck left its route. Streams give durability (pending
until `XACK`), shared consumption with no coordination, and recovery of a dead
worker backlog via `XAUTOCLAIM`.

**Alternatives.** (a) Streams for everything — retention and consumer groups are
pure overhead for data obsolete in 2 seconds, and an untrimmed stream grows without
bound. (b) Pub/Sub for everything — an email published while no worker is connected
is simply gone. (c) A real broker (RabbitMQ, SQS) for email — better tooling, but a
second piece of infrastructure to run and monitor for a queue carrying a handful of
messages an hour.

**Trade-off.** Two primitives to understand instead of one. And Pub/Sub means a
reconnecting dashboard has a gap in its event history — acceptable because it
re-fetches a snapshot on connect, which is why the frontend is
snapshot-then-stream rather than stream-only.

**At scale.** Thousands of sockets: unchanged, since fan-out is per-tenant-channel
per-process. Redis Cluster does not support pattern subscriptions across slots, so
the super-admin watch-all-tenants mode would need to enumerate channels or move to
a dedicated fan-out service. The email stream would move to SQS once volume
justified the operational separation.

---

## 5 · MQTT ingestion architecture

**Problem.** Ingest at-least-once telemetry from many devices without letting
database latency propagate back to the broker, and without letting one malformed or
hostile message stop the pipeline.

**Decision.** paho-mqtt with its threaded network loop, handing messages to a
**bounded `asyncio.Queue`** via `call_soon_threadsafe`, consumed by N async
processor tasks. The network thread does nothing beyond enqueueing.

**Why.** paho reconnect and backoff behaviour is the most battle-tested in Python,
and its constraint — callbacks run on a network thread — is turned into the design
rather than fought. If the callback did database work, the broker TCP receive
buffer would fill during any database slowdown and the problem would propagate
outward from a slow disk to every publisher.

**Alternatives.** (a) `aiomqtt` — genuinely nicer async ergonomics; paho chosen for
reconnect maturity, and the queue hand-off is needed either way to decouple from
database latency. (b) Writing directly in the callback — the failure above. (c) An
unbounded queue — turns a database slowdown into an OOM kill, strictly worse than
losing telemetry.

**Trade-off.** On overflow, telemetry is dropped. Explicitly chosen: bounded and
loud beats unbounded and fatal. The policy is **drop oldest**, because the newest
position is the valuable one — dropping the newest would mean a permanently stale
map during a backlog. Drops are counted and logged at ERROR, throttled to one line
per 100, so they are an operational signal rather than silent data loss.

**QoS 1, not 2.** At-least-once plus the `UNIQUE (trip_id, message_id)` index *is*
exactly-once persistence, at half the round trips of QoS 2. The clearest example in
this system of pushing a distributed-systems guarantee into a database constraint.

**At scale.** Past one replica, set `RUN_WORKERS=false` on the API and run a
dedicated worker deployment — otherwise every replica subscribes and each tries to
persist every message (safe, thanks to the index, but wasteful). At 100 000
vehicles, MQTT **shared subscriptions** (`$share/group/topic`) let the broker
load-balance across consumers, which is the intended horizontal path.

---

## 6 · WebSockets

**Problem.** Push live positions to many dashboards without polling, and without a
slow client affecting ingestion.

**Decision.** `/ws/live` with the JWT in the query string, one Redis subscription
per tenant per process, one bounded queue per socket, and two concurrent tasks
(sender and receiver) per connection.

**JWT in the query string.** The browser `WebSocket` constructor takes a URL and a
subprotocol list — there is no way to set an `Authorization` header on the upgrade.
Alternatives: a cookie (brings CSRF surface to the whole API, plus cross-site
cookie problems for a separately hosted frontend); smuggling the token in
`Sec-WebSocket-Protocol` (abuses a negotiation header, confuses proxies);
authenticating in the first frame after accept (means accepting unauthenticated
sockets, so an attacker can hold connections open — a cheap exhaustion vector).
**The real cost is that URLs get logged**, mitigated by a 60-minute token TTL and a
deployment requirement to exclude query strings from access logs on this path. That
mitigation is an operational obligation, not something the code can enforce — which
is why it is called out in the deployment doc rather than left implicit.

**Slow consumers.** Each socket has its own 200-message queue and its own sender
task. The tenant pump only calls `put_nowait`; it never awaits a socket write. A
client on hotel wifi slows only itself, and on overflow its *oldest* message is
dropped — correct here because every telemetry event is a full state snapshot for
that vehicle rather than a delta, so a client that skips ahead still converges.

**Trade-off.** Per-socket queues cost memory: 200 events × ~300 bytes × sockets. At
10 000 sockets that is ~600 MB, the point at which queue depth becomes a tuning
parameter rather than a constant.

**Read-only protocol.** The client may send `ping` and nothing else. A WebSocket is
bidirectional and it is tempting to accept commands on it — that would mean a
second authorization surface with no HTTP status codes and no request logging. All
mutations stay on REST.

**At scale.** Sockets are stateless with respect to each other, and Redis delivers
to every subscribed process, so scaling is adding replicas — no sticky sessions.
Past a few thousand per process the answer is more processes; past tens of
thousands, a dedicated fan-out tier so API deploys stop disconnecting dashboards.

---

## 7 · Rate limiting

**Problem.** Protect login from brute force and the API from abuse, consistently
across replicas.

**Decision.** A **sliding-window log** in Redis — a sorted set of request
timestamps — implemented as a **single Lua script**, applied through FastAPI
**dependencies** rather than middleware.

**Sliding window over fixed window.** A fixed window (`INCR` a per-minute key) is
one round trip and O(1) memory, but has a boundary burst: with a 5/minute limit a
client can send 5 requests at 11:59:59 and 5 more at 12:00:00 — ten in one second,
all within limit. For a login throttle that is a 2x weakening of exactly the
control that matters. The sliding window holds the limit over *every* window
position, at O(limit) memory per key — fine, because the limits are tens of
requests, not millions.

**Why Lua.** The trim-count-add sequence must be atomic *on the server*. As
separate commands, two concurrent requests can both count N-1 and both insert,
letting a limit of N admit N+1. A pipeline does not fix this — pipelining is not
mutual exclusion. `tests/integration/test_rate_limiting.py` fires 50 concurrent
requests against a limit of 10 and asserts exactly 10 allowances.

**Why dependencies, not middleware.** Middleware runs before authentication and
before routing, so it cannot key on user id (the API limit is per user — a fleet
office behind one NAT would otherwise share one budget) and cannot know which
endpoint policy applies without re-deriving the routing table. As dependencies, the
policy is declared next to the endpoint it protects and composes with the auth
dependency it needs.

**Why Redis.** Per-process counters multiply the effective limit by the replica
count and reset on every deploy. Neither is acceptable for a login throttle.

**When Redis is unavailable.** Configurable, because it is a business decision.
`fail_open` (default) allows traffic, logs at ERROR, and flags the result as
degraded — chosen because a Redis outage would otherwise take down the whole API,
converting a degraded security control into a total outage. Exposure is bounded:
login still pays the bcrypt cost, authentication still applies, and the failure is
loud. `fail_closed` returns 503 and is correct where brute-force resistance is a
compliance requirement.

**Trade-off.** O(limit) memory per identity and one Redis round trip per request.
Keys carry a TTL so idle identities are not retained forever.

**Not applied to MQTT ingestion.** 100 000 devices publishing every 2 seconds is
normal traffic, not abuse; a user-shaped limit there would drop legitimate
telemetry. Ingestion is bounded by the queue instead — backpressure, not rejection.

**At scale.** The sorted sets shard naturally by key, so Redis Cluster works
unchanged. At very high request rates, a two-tier approach (a permissive in-process
counter in front of the Redis check) removes most round trips at the cost of slight
over-admission.

---

## 8 · Idempotency

**Problem.** Clients retry. A retried write must not duplicate work.

**Decision.** Four different mechanisms, because idempotency is not one problem:

| Operation | Mechanism | Why this one |
|---|---|---|
| Stop trip | Compare-and-set on `status` | *Naturally* idempotent — the row is the state. A duplicate updates zero rows and cannot move a recorded `ended_at` |
| Start trip | Partial unique index | *Structurally* idempotent — a duplicate cannot create a second active trip |
| Telemetry | `UNIQUE (trip_id, message_id)` with `ON CONFLICT DO NOTHING` | Duplicates are the common case under QoS 1, not an edge case |
| Route upload, and retried creates generally | `Idempotency-Key` header in Redis | The only case the schema cannot express — nothing forbids two similar routes, nor should it |

**Why not one mechanism for everything.** An `Idempotency-Key` on telemetry would
mean a Redis round trip per message for a guarantee the unique index already gives
for free. Conversely, a database constraint cannot express that this *create* is a
retry of that one.

**The ordering detail that matters.** The stored response is written **after** the
transaction commits, via `BackgroundTasks`. Writing it inline creates a real bug:
the handler succeeds, the response is stored, the commit then fails, and the client
retry is served a cached `201` for a trip that does not exist. Dependency teardown
(the commit) happens before the response is sent and background tasks run after, so
that ordering is exactly what is required.

**Trade-off.** The remaining race: a retry arriving between the commit and the
background task receives `409 in progress`. That is a correct answer for a request
that genuinely is still finishing, and the next retry replays.

**Also.** The stored record includes a hash of the request body, so reusing one key
with a *different* body is rejected rather than silently answered with the wrong
resource.

**At scale.** Unchanged. The Redis keys are TTL-bounded at 24 hours.

---

## 9 · Route deviation processing

**Problem.** Detect when a vehicle leaves its planned route and alert once — not
once per telemetry point.

**Decision.** A **two-state machine per trip** (`ON_ROUTE` / `DEVIATED`) whose state
lives in PostgreSQL as an open `route_deviations` row, **plus** hysteresis, **plus**
a Redis cooldown. Three mechanisms, each solving a different failure.

**State transitions stop the email storm.** Alerts fire on the
`ON_ROUTE -> DEVIATED` *edge* only. A vehicle parked 2 km off route emitting every
2 seconds produces exactly one alert, indefinitely, because it never re-crosses the
edge. This is correctness from the state machine, not throttling.

**Hysteresis stops flapping.** Leaving requires `distance > threshold`; returning
requires `distance <= threshold - hysteresis`. With 150 m and 100 m, a vehicle must
get back within 50 m to clear. Without the gap, a vehicle sitting at exactly 150 m
with a few metres of GPS noise would flip state several times a minute — and each
flip is a legitimate edge, so the state machine alone would not save us.

**The cooldown is the belt for pathological input.** A vehicle genuinely weaving in
and out produces real edges; the cooldown caps email volume per trip regardless of
how the state moves.

**State in PostgreSQL, not worker memory.** A restarted or rescheduled processor
resumes with the correct state instead of re-alerting on a deviation it already
reported; several concurrent processors agree because they read the same row; and
the operator-visible history and the state machine state are the same record, so
they cannot disagree.

**Suppressed alerts are still recorded.** `delivery_status = SUPPRESSED` — the event
happened and is visible in-app, only the email was withheld. Silently dropping it
would make the dedup policy indistinguishable from lost alerts.

**Why plain Python geodesy, not PostGIS.** The only geometric question is
point-to-polyline distance, once per message, on a route of a few thousand
vertices — microseconds of arithmetic, computed exactly. PostGIS would add an
extension many managed tiers gate, a second geometry type system, and a network
round trip per reading. Haversine on a sphere is within about 0.5% of an
ellipsoidal calculation, which against a 150 m threshold is sub-metre — far below
GPS noise, the actual error term. The upgrade path is additive and confined to one
function body.

**Trade-off.** O(segments) per reading. At 20 000 points that is roughly 2 ms in
CPython, acceptable at these rates. If it mattered, the fix is searching near the
previously matched segment index, not a bounding-box guess.

**At scale.** Parsed geometry is cached per route in-process (a per-message cache
would never hit, which is the whole point of caching it). At 100 000 vehicles the
deviation evaluation is the dominant CPU cost in the pipeline, and the answer is
more worker processes — it parallelises perfectly, because each trip state is an
independent row.

---

## 10 · Email delivery

**Problem.** Deviation alerts must actually reach people, and SMTP is a
multi-second network call that can fail.

**Decision.** An `EmailProvider` abstraction with three implementations
(`Smtp`, `Console`, `Mock`), a durable Redis-stream queue, and a separate worker
with bounded retries.

**The abstraction earns its place.** The application depends on `EmailProvider`;
nothing above that module knows SMTP exists. Adding SES or Postmark is a class plus
one line in the factory — no change to `AlertService`, the worker, or any test.
`ConsoleEmailProvider` is the local-development default so a developer with no SMTP
credentials still sees exactly what would have been sent; `MockEmailProvider`
records messages for assertions. Those two are not the same thing, and collapsing
them would be a mistake: one is an operator affordance, the other a test double.

**Rendering happens before the provider is chosen**, so every provider receives
identical content and the console preview cannot drift from production output.

**Why a durable queue rather than `BackgroundTasks`.** `BackgroundTasks` runs in the
same process after the response; a deploy or crash in between silently drops the
work, and it competes with request handling for the event loop. For email that is
the wrong trade.

**Retry policy.** Bounded attempts with exponential backoff, and a
permanent/transient distinction: a rejected recipient or bad credentials can never
succeed, so retrying only holds up every job behind it. After the final attempt the
message is acknowledged and the alert row is marked `FAILED` with the error — a
poison message must not block the queue, and the row is where the failure stays
visible.

**Trade-off.** SMTP runs in a worker thread (`asyncio.to_thread`), because there is
no mature stdlib async SMTP client. Acceptable: the worker is a background task, so
a thread blocking for the 15-second timeout costs nothing on the request path.

**At scale.** Multiple workers share the stream through the consumer group with no
coordination. Past a few thousand alerts an hour, a provider API with batch sends
replaces SMTP — behind the same interface.

---

## 11 · Telemetry storage

**Problem.** Store millions of readings a day while keeping trip playback, charts
and export fast.

**Decision.** One `telemetry_readings` table with a `BIGINT` identity key,
`(trip_id, recorded_at)` as the primary index, roll-up counters on `trips`, and a
presence cache on `vehicles`. No partitioning yet.

**Why a monotonic key here but UUIDs elsewhere.** This is an append-only time series
that nobody addresses individually by URL. A monotonic key keeps B-tree inserts at
the right edge of the index rather than scattering random pages — at millions of
rows a day, that is the difference between a mostly-cached index and one that
thrashes. Business entities keep UUIDs because they appear in URLs and MQTT topics,
where a sequential id leaks volume and invites enumeration. Different access
pattern, different key.

**Roll-ups instead of aggregates.** Without `telemetry_count` and `distance_meters`
on `trips`, every trip-list row would aggregate over the largest table in the
schema. They are updated as `SET x = x + :delta` so concurrent processors cannot
lose an increment.

**Both clocks stored.** `recorded_at` (device) and `ingested_at` (server). Keeping
both makes ingestion lag measurable, which is the first thing you want during an
incident.

**Why not partitioned now.** Partitioning adds partition creation, constraint-
exclusion caveats and a maintenance job, to solve a problem this system does not
have. The index that would become the partition key already exists, so adopting it
is a migration rather than a redesign. Building it now would be exactly the
over-engineering the brief warns against.

**Trade-off.** At around 100 M rows, index maintenance and vacuum pressure become
real and partitioning stops being optional.

**At scale.** ~100 M rows: monthly range partitions on `recorded_at`, and dropping
old data becomes `DETACH` rather than `DELETE`. ~1 B rows: a time-series store
(Timescale) or Citus sharded by `organization_id`. The repository interface is the
seam; nothing above it changes.

---

## 12 · Background jobs

**Problem.** Slow work must not sit in the request path, but not all deferred work
has the same durability requirement.

**Decision.** Three mechanisms, matched to consequence.

| Work | Mechanism | Why |
|---|---|---|
| Alert email | Redis stream + worker | Losing one is a product failure |
| Telemetry processing | Bounded queue + N tasks | Decouples the broker from database latency |
| Live event publish, idempotency record | `BackgroundTasks` | Loss-tolerant, and must run *after* the commit |
| CSV generation | Streaming response | Not deferred — the user is waiting. Bounded memory instead |

**Why no Celery / ARQ / RQ.** A task queue is the right answer when there are many
job types, scheduled work, fan-out, or a need for retry visibility across a fleet of
workers. Here there is exactly one durable job type — send an email — at a handful
an hour. Celery would add a dependency, a second serialisation format, a broker
configuration and a worker deployment, to replace roughly 150 lines using
infrastructure already present for other reasons. If a second or third job type
appeared (report generation, scheduled exports, an offline-vehicle sweeper), that
calculus flips and a real task queue becomes the correct move.

**Trade-off.** No scheduled or periodic jobs, which is why the `VEHICLE_OFFLINE`
alert type is modelled but not raised — it needs a sweeper. Stated as a limitation
rather than half-built.

**At scale.** The email worker scales by adding consumers to the group. Scheduled
work arrives with the first genuine need for it, and that is the moment to
introduce a scheduler rather than inventing one now.

---

## 13 · Horizontal scaling

**Problem.** Every component must scale without a rewrite.

| Component | Now | To scale |
|---|---|---|
| API | Stateless — JWT auth, no server-side sessions | Add replicas behind a load balancer. Nothing sticky |
| WebSockets | Per-process subscriptions; Redis delivers to all processes | Add replicas. No sticky sessions, no coordination |
| MQTT consumer | In-process, one per replica | `RUN_WORKERS=false` on the API plus a worker deployment, then MQTT shared subscriptions to load-balance |
| Email worker | In-process consumer-group member | Same split; the consumer group already supports many members |
| PostgreSQL | Single primary, per-process pool | Read replicas for reporting, PgBouncer for connection count, partition telemetry |
| Redis | Single instance | Redis Cluster (note: no cross-slot pattern subscriptions) or separate instances per responsibility |

**The one thing that is not yet scale-ready, stated plainly.** Workers run in the
API process by default. That is correct and simpler for one replica, but past one,
every replica subscribes to MQTT and each tries to persist every message. The
unique index makes that *safe* — no duplicate rows — but not efficient. The fix is
configuration (`RUN_WORKERS=false`) plus a second deployment, not a refactor:
`MqttConsumer` and `EmailWorker` take their collaborators as constructor arguments
and know nothing about FastAPI.

**Why this was acceptable to ship.** One deployment unit, one log stream and one set
of credentials for a reviewer to run is worth a great deal for something someone
else has to start. The boundary is drawn so that the split is a deployment change.

---

## 14 · Deliberate non-decisions

Things not built, and why. Each is a real gap rather than an oversight.

| Not built | Why | When it becomes necessary |
|---|---|---|
| PostGIS | One exact distance query does not justify an extension | Corridor polygons, spatial joins, nearest-depot queries |
| Refresh tokens | 60-minute access tokens plus re-login; rotation is real added surface | Sessions expected to last days |
| Token revocation list | `jti` is in the token, but the user row is re-read on every request, so deactivation is already immediate | Revoking one session without deactivating the account |
| Celery | One job type at low volume | A second or third job type, or scheduled work |
| Telemetry partitioning | Complexity now for a problem at ~100 M rows | ~100 M rows |
| Row-Level Security | `TenantScope` plus denormalised `organization_id` plus tests; RLS also conflicts with transaction pooling | A tenant requiring database-enforced separation |
| Offline-vehicle alerts | Needs a scheduler; presence is already derived and the alert type is modelled | Customers wanting to be paged on device silence |
| OpenTelemetry tracing | Structured logs with `request_id` answer the questions a single service raises | More than one service in the request path |
