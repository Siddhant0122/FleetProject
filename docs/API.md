# API reference

Base path `/api/v1`. Interactive docs at `/docs` (disabled when
`ENVIRONMENT=production` — publishing a complete, accurate map of the API surface
to unauthenticated callers is free reconnaissance).

Health endpoints are unprefixed and unauthenticated, because probes cannot log in
and an orchestrator should not need to know the API version.

---

## Authentication

```http
POST /api/v1/auth/login
Content-Type: application/json

{"email": "dispatch@northwind.example.com", "password": "..."}
```

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 3600,
  "user": {
    "id": "…", "email": "…", "full_name": "…",
    "role": "ORG_USER",
    "organization_id": "…",
    "organization_name": "Northwind Logistics",
    "permissions": ["export_data", "operate_trips", "read_fleet"],
    "receives_alerts": true,
    "last_login_at": "2026-03-01T11:58:02Z"
  }
}
```

Send it as `Authorization: Bearer <access_token>`.

**Token claims.** `sub` (user id), `role`, `org` (organization id, **null** for
`SUPER_ADMIN`), `jti`, `iat`, `exp`, `iss`. The `org` claim is the only source of
tenant scope for a normal user — no request body or query parameter can widen it.

**The user row is re-read on every request.** A token is cryptographically valid
for 60 minutes, but that says nothing about the *current* state of the account. So
deactivating a user or a tenant takes effect immediately rather than at token
expiry. The cost is one indexed primary-key lookup per request, which is the right
price for revocation that actually works.

**`permissions` is a UX affordance.** It lets the frontend hide controls the caller
cannot use, so the client does not keep a second, drifting copy of the role table.
The backend re-checks every permission on every request; a client that ignores the
list gains nothing but 403s.

### Roles

| Role | Organization | Can |
|---|---|---|
| `SUPER_ADMIN` | `null` | Everything, across all tenants. The only role that creates organizations and users |
| `ORG_ADMIN` | required | Manage its own fleet: vehicles, routes, trips, exports |
| `ORG_USER` | required | Operate trips, read its fleet, export |

The brief specifies only *User* and *Super Admin*. `ORG_ADMIN` exists because
"who may add a vehicle to my fleet?" is a real question in a multi-tenant product,
and answering it with "only the platform operator" makes the super admin a
bottleneck. The permission surface stays a single enum plus one table
(`domain/users/roles.py`), not a policy engine.

There is **no registration endpoint**. Accounts exist only because a super admin
created them.

---

## Conventions

### Error envelope — every non-2xx response

```json
{
  "error": {
    "code": "duplicate_active_trip",
    "message": "This vehicle already has a running trip.",
    "details": {"active_trip_id": "…"},
    "request_id": "a1b2c3d4"
  }
}
```

One shape for 401, 403, 404, 409, 422, 429 and 500, so the frontend has one error
path and support can ask for a `request_id` instead of a screenshot. The same
`request_id` appears in the `X-Request-ID` response header and in every server log
line for that request.

| Code | HTTP | Meaning |
|---|---|---|
| `authentication_failed` | 401 | Missing, malformed or rejected token; bad credentials |
| `token_expired` | 401 | Distinct so the client re-logs in rather than treating it as bad credentials |
| `authorization_failed` | 403 | Authenticated, but the role lacks the permission |
| `resource_not_found` | 404 | Missing **or** belonging to another tenant — deliberately indistinguishable |
| `resource_conflict` | 409 | Unique constraint (slug, device code, route name, email) |
| `invalid_trip_state` | 409 | Illegal state-machine transition |
| `duplicate_active_trip` | 409 | The vehicle already has a running trip |
| `idempotency_conflict` | 409 | The same `Idempotency-Key` with a different body |
| `validation_error` | 422 | Request validation; `details.errors` lists field errors |
| `invalid_route` | 422 | Upload rejected — unparseable, unsafe XML, too large, too many points |
| `rate_limit_exceeded` | 429 | Carries a `Retry-After` header |
| `service_unavailable` | 503 | A dependency is unavailable |
| `internal_error` | 500 | Unexpected. Generic message; the traceback stays in the logs |

Internal details never reach a client: database errors and unhandled exceptions are
logged with a full traceback and answered with a deliberately vague message.
Returning `str(exc)` is the single most common way applications leak file paths,
SQL and secrets.

### Pagination

```json
{"items": [...], "total": 137, "limit": 50, "offset": 0, "has_more": true}
```

`limit` defaults to 50 and is capped at 200 — without a cap, `?limit=1000000` turns
any list endpoint into a full-table export and an API-process OOM. `total` is
tenant-scoped: a leaked count is a smaller leak than leaked rows, but it still
reveals another tenant fleet size.

### Tenant scope

Every list and detail endpoint is scoped to the caller organization. Endpoints
returning tenant-owned data accept an optional `?organization_id=`:

| Caller | `organization_id` | Result |
|---|---|---|
| Super admin | omitted | All organizations |
| Super admin | provided | Narrowed to that organization |
| Org user | own id | No-op — the frontend may send it unconditionally |
| Org user | another id | **404** |

### Idempotency

`POST` endpoints that create or transition state accept `Idempotency-Key`. A retry
with the same key returns the original response instead of repeating the work.
Reusing a key with a different body is a `409`.

Note that start and stop are *already* safe without a key — start via the partial
unique index, stop via a compare-and-set on `status`. The header exists so a client
whose response was lost receives the original `201`/`200` rather than a `409` it
has to interpret.

---

## Endpoints

### Auth

| Method | Path | Notes |
|---|---|---|
| `POST` | `/auth/login` | 5/min/IP. Unknown email, wrong password, deactivated user and deactivated tenant all return the identical 401 — distinguishing them would be an account-enumeration oracle |
| `GET` | `/auth/me` | Current user, role, permissions |
| `POST` | `/auth/password` | Change **your own** password; requires the current one |
| `GET` | `/auth/session` | Token TTL and the server thresholds the client renders with |

`/auth/password` requires the current password even though the caller is already
authenticated: it means a stolen *token* cannot be escalated into permanent account
takeover. There is deliberately **no admin password-reset endpoint** — an admin who
can set another password can impersonate that user silently, so recovery is an
operator action rather than an HTTP surface.

### Organizations and users — super admin

| Method | Path | Notes |
|---|---|---|
| `GET` | `/organizations` | With per-tenant counts. 403 for org users |
| `POST` | `/organizations` | `{name, slug, contact_email?}` |
| `GET` | `/organizations/{id}` | Super admin: any. Org user: **own only**, else 404 |
| `PATCH` | `/organizations/{id}` | `{name?, contact_email?, is_active?}`. No `slug` — it appears in logs and tooling, so renaming would break external references |
| `GET` | `/organizations/{id}/users` | |
| `POST` | `/organizations/{id}/users` | Invite. Returns `generated_password` **once** if the server generated one |
| `PATCH` | `/organizations/{orgId}/users/{userId}` | |

The target organization comes from the **path**, and `UserCreateRequest` has no
`organization_id` field at all — so there is no path-says-A-body-says-B ambiguity.
`extra="forbid"` on every request model means an attempt to send one is a 422 rather
than a silently ignored field, which is what keeps a real privilege-escalation
attempt visible in the logs.

`role` is restricted to org-scoped values: no HTTP request can mint platform-wide
access.

### Fleet and vehicles

| Method | Path | Notes |
|---|---|---|
| `GET` | `/fleet/snapshot` | Full fleet state for the live map |
| `GET` | `/vehicles` | `?search=&include_inactive=&organization_id=` |
| `POST` | `/vehicles` | Super admins must specify `organization_id` |
| `GET` | `/vehicles/{id}` | |
| `PATCH` | `/vehicles/{id}` | No `device_code` — it is printed on the asset and referenced by the installed device configuration, so a PATCH would desynchronise the two |

`/fleet/snapshot` lives under its own prefix rather than `/vehicles/snapshot` to
avoid competing with `/vehicles/{vehicle_id}`; a literal segment sharing a prefix
with a path parameter resolves by declaration order, which is a fragile thing to
depend on.

It is unpaginated because a map must plot the whole fleet — paginating would just
mean N requests, and the bound is the tenant. The response includes
`offline_threshold_seconds` so presence badges use the server threshold rather than
a hardcoded copy that could drift.

Each vehicle carries derived presence (`ONLINE`, `STALE`, `OFFLINE`,
`NEVER_SEEN`), `seconds_since_seen`, `last_position`, `active_trip_id` and
`telemetry_topic`. Presence is **never stored** — a boolean is wrong the moment a
device stops talking, because the event that should flip it is the absence of an
event.

### Trips

| Method | Path | Notes |
|---|---|---|
| `POST` | `/vehicles/{id}/trips/start` | 201. `{planned_route_id?, notes?}`. 409 if already running |
| `POST` | `/vehicles/{id}/trips/stop` | 200 |
| `POST` | `/vehicles/{id}/trips` | 201. Pre-create in `NOT_STARTED` (dispatch planning) |
| `GET` | `/vehicles/{id}/trips` | `?status=` |
| `GET` | `/trips` | `?status=&vehicle_id=&organization_id=` |
| `GET` | `/trips/{id}` | |
| `POST` | `/trips/{id}/start` | `NOT_STARTED -> RUNNING` |
| `POST` | `/trips/{id}/stop` | Idempotent: returns `idempotent_replay: true` if already stopped |
| `POST` | `/trips/{id}/route` | Attach or change the planned route |

**States.** `NOT_STARTED -> RUNNING -> COMPLETED`, plus `NOT_STARTED -> CANCELLED`.
Invalid transitions return `409 invalid_trip_state` naming both the current state and
what was attempted — "invalid transition" alone gives an operator nothing to act on.

**On the two stop endpoints.** The vehicle-scoped one answers "stop whatever this
vehicle is doing" and cannot be idempotent, because *the running trip* stops existing
once stopped. The trip-scoped one can, because the trip id still resolves. Both exist
for that reason.

**On `NOT_STARTED`.** The brief lists it as a state while also describing start-trip
as the creating action. Both are supported: a trip may be pre-created with its planned
route (dispatch assigns work in advance) and started later, or created already
`RUNNING` by the start endpoint. One transition table governs both, so there is no
second implementation to keep in sync. The partial unique index constrains only
`RUNNING`, so several pending trips may coexist with a running one.

### Telemetry and export

| Method | Path | Notes |
|---|---|---|
| `GET` | `/trips/{id}/telemetry` | Paginated full readings. `?since=&until=` |
| `GET` | `/trips/{id}/track` | GPS trail only, `?max_points=` (default 2000) |
| `GET` | `/trips/{id}/deviations` | Deviation episodes for this trip |
| `GET` | `/trips/{id}/export` | Streaming CSV. 10/min/user |

Two shapes for the same data because two consumers want different things: a
20 000-point trail as full reading DTOs is roughly 4 MB of JSON, as track points
roughly 600 KB — and a map cannot render more points than it has pixels. The response
sets `downsampled: true` when decimation happened, so the client can say so rather
than silently displaying a lossy path.

The export streams via keyset pagination, so peak memory is one batch regardless of
trip length. Because status and headers are already sent once streaming begins, a
mid-stream failure cannot become a 500 — which is why authorization is resolved
*before* the first byte, and why the file ends with a completion marker so a truncated
download is detectable.

### Routes

| Method | Path | Notes |
|---|---|---|
| `GET` | `/routes` | Metadata only — no geometry |
| `POST` | `/routes` | `multipart/form-data`: `file` (.kml), `name`, `description?`, `organization_id?`. 10 per 5 min |
| `GET` | `/routes/{id}` | Includes coordinates, `?max_points=` |
| `DELETE` | `/routes/{id}` | 204 |

The list omits geometry deliberately: a page of 50 routes at 20 000 points each is
tens of megabytes the picker never draws.

Upload defences, in the order they run: rate limit; a `content-length` pre-check; a
**capped streaming read** (the check that actually protects memory — verifying the
size of something already loaded is too late); an extension check (a hint only, since
filenames are trivially forged); a `defusedxml` parse with `forbid_dtd=True`, blocking
XXE and billion-laughs; then coordinate ranges and a point-count cap.

Exceeding the point cap is a **rejection, not a truncation** — silently keeping the
first 20 000 points would give the customer a route that is not the one they uploaded,
and deviation alerts they cannot explain. Non-fatal observations come back in
`warnings` (duplicates collapsed, segments joined, altitude ignored) so a user can
tell whether the file was understood as intended.

`DELETE` relies on `ON DELETE SET NULL` for referencing trips: recorded deviations
survive and only the plan pointer is cleared. Cascading would silently delete journey
history.

### Alerts

| Method | Path | Notes |
|---|---|---|
| `GET` | `/alerts` | `?alert_type=&severity=&vehicle_id=&trip_id=&since=&organization_id=` |
| `GET` | `/alerts/{id}` | |
| `GET` | `/deviations` | `?open_only=true` — which vehicles are off route *right now* |

`severity` is filtered **server-side** so `total` and the returned page agree; a
client-side filter would narrow the rows while leaving `total` counting the
unfiltered set, and the pager would disagree with the list.

Each alert exposes `delivery_status`. That is load-bearing for an operator: `SENT`,
`PENDING`, `FAILED`, `SUPPRESSED` (deliberately withheld by the cooldown) and
`NOT_APPLICABLE` (in-app only, or no opted-in recipients) are five genuinely
different situations, and without the field the dedup policy is indistinguishable
from lost alerts.

### Health

| Method | Path | Notes |
|---|---|---|
| `GET` | `/health` | Liveness. Touches **no** dependency |
| `GET` | `/ready` | Readiness. Checks PostgreSQL and Redis |

Split on purpose. A dependency check in `/health` would make a database blip restart
every replica at once, turning a recoverable incident into a full outage. `/ready`
reports `degraded` rather than unavailable when only Redis is down, because the
product still serves auth, history and every REST read without it.

---

## WebSocket — `/ws/live`

```
ws://localhost:8000/ws/live?token=<jwt>[&organization_id=<uuid>]
```

The token is in the query string because the browser `WebSocket` constructor cannot
set request headers on the upgrade. The alternatives and their costs are analysed in
[DESIGN_DECISIONS.md](DESIGN_DECISIONS.md#6--websockets); the operational
consequence is that **the reverse proxy must not log query strings on this path** —
see [DEPLOYMENT.md](DEPLOYMENT.md).

`organization_id` is super-admin only and can only *narrow*. An org user passing
another tenant id is closed with `4403`.

### Server to client

Every frame is JSON, discriminated on `type`.

```jsonc
// on connect
{"type":"connected","organization_id":"…|null","scope":"organization|all",
 "server_time":"2026-03-01T12:00:00Z"}

// per reading
{"type":"telemetry","organization_id":"…","vehicle_id":"…","trip_id":"…",
 "message_id":"…","latitude":12.9716,"longitude":77.5946,
 "temperature_c":26.4,"humidity_pct":61.2,"dew_point_c":18.1,
 "elevation_m":912.0,"route_distance_meters":42.7,"off_route":false,
 "recorded_at":"2026-03-01T12:00:00Z"}

// deviation raised or route returned
{"type":"alert","organization_id":"…","alert_id":"…",
 "alert_type":"ROUTE_DEVIATION","severity":"WARNING",
 "title":"…","message":"…","vehicle_id":"…","trip_id":"…",
 "created_at":"…"}

// trip started or stopped, so other viewers stay in sync
{"type":"trip","organization_id":"…","trip_id":"…","vehicle_id":"…",
 "status":"RUNNING","occurred_at":"…"}

{"type":"pong","server_time":"…"}
{"type":"error","code":"…","message":"…"}
```

### Client to server

`{"type":"ping"}` — and nothing else. A WebSocket is bidirectional and it is
tempting to accept commands on it; that would mean a second authorization surface
with no HTTP status codes and no request logging. All mutations stay on REST.

### Close codes

| Code | Meaning | Client should |
|---|---|---|
| `4401` | Authentication failed | **Not retry.** Clear the session, go to login |
| `4403` | Scope not permitted | **Not retry** |
| `4429` | Too many handshake attempts | Retry after a backoff |
| `4503` | Server shutting down | Reconnect with backoff |
| `1000` | Idle timeout (90 s without a ping) | Reconnect |

The `4401`/`4403` distinction matters: retrying a rejected token forever is how a
client turns an expired session into a hot loop. The socket is *accepted* and then
closed with an application code rather than rejected at the HTTP layer, because a
bare rejection surfaces in the browser only as a generic connection failure — the
client cannot see the reason and therefore cannot know that retrying is pointless.

### Client expectations

- **Snapshot then stream.** Fetch `/fleet/snapshot` once, then apply deltas. Without
  it the map is blank until every vehicle happens to publish — up to a full heartbeat
  interval of an apparently broken dashboard. The alternative fix, polling, is what
  this design exists to avoid.
- **Reconnect with jittered exponential backoff** (1 s to 30 s). Jitter matters: after
  a backend restart, un-jittered clients reconnect in lockstep and stampede.
- **Ping every ~25 s.** The server closes idle sockets after 90 s, because a TCP
  connection to a sleeping laptop can stay nominally open for many minutes while
  holding a Redis subscription and a queue for nobody.
- **Every telemetry event is a full snapshot** for that vehicle, not a delta. A client
  that drops messages still converges — which is what makes the server drop-oldest
  overflow policy safe.

---

## Rate limits

| Bucket | Default | Keyed by |
|---|---|---|
| Login | 5 / 60 s | Client IP |
| API (blanket) | 100 / 60 s | User id |
| Writes | 30 / 60 s | User id |
| Export | 10 / 60 s | User id |
| Route upload | 10 / 300 s | User id |
| WS handshake | 20 / 60 s | Client IP |

All configurable via `RATE_LIMIT_*`. `429` responses carry `Retry-After`, derived
from the oldest surviving entry in the window — so the retry points at the moment a
slot actually frees up rather than at an arbitrary delay.

The blanket API limit is applied at router-include time, so a newly added endpoint is
protected **by default**. The opposite default — opt-in per route — is how an
unprotected endpoint ships.

Login is keyed by IP because the caller has no identity yet; everything else is keyed
by user, because a fleet office behind one NAT would otherwise share a single budget
and lock each other out.

MQTT telemetry ingestion is deliberately **not** rate-limited: see
[DESIGN_DECISIONS.md](DESIGN_DECISIONS.md#7--rate-limiting).

---

## MQTT topics

```
<MQTT_TOPIC_PREFIX>/telemetry/<vehicle_uuid>     device  -> backend
<MQTT_TOPIC_PREFIX>/commands/<vehicle_uuid>      backend -> device (reserved)
```

Payload:

```json
{
  "message_id": "550e8400-e29b-41d4-a716-446655440000",
  "vehicle_id": "…",
  "latitude": 12.9716, "longitude": 77.5946,
  "temperature": 26.4, "humidity": 61.2, "dew_point": 18.1,
  "elevation": 912.0,
  "timestamp": "2026-03-01T12:00:00Z"
}
```

`message_id` is the idempotency key for the `(trip_id, message_id)` unique index. A
device that omits it gets a synthetic one, which means a QoS 1 redelivery from that
device *can* duplicate — logged as a device-quality problem rather than silently
tolerated.

**What the payload may not decide.** `organization_id` and `trip_id` are resolved
server-side from the vehicle row and its running trip; a payload claiming either is
ignored. `vehicle_id` comes from the topic, and if the payload copy disagrees the
message is rejected rather than guessed at. Since `broker.emqx.io` is a public broker
where anyone can publish, a payload is treated exactly like an anonymous HTTP body:
parsed, range-checked, cross-field validated (dew point cannot exceed temperature),
and stripped of anything it should not influence.

`MQTT_TOPIC_PREFIX` namespaces topics per deployment. On a shared public broker that
is what stops two people running this project from reading each other telemetry.
