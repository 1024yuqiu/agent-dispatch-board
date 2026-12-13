# Architecture

## Components

| Module | Role |
|---|---|
| `dispatchboard.models` | Frozen dataclasses: `Task`, `Revision`, `Event`, `Actor`; status and event enums |
| `dispatchboard.clock` | `Clock` protocol, `SystemClock`, `FakeClock`, fixed-width ISO 8601 UTC helpers |
| `dispatchboard.storage` | `Repository`, `UnitOfWork` and `ReadView` protocols; `SqliteRepository`; versioned SQL migrations |
| `dispatchboard.service` | `DispatchService`, which owns every rule about briefs, leases, fencing, reviews and the reaper |
| `dispatchboard.acceptance` | Completion evidence, evidence-presence checks and trusted-check records |
| `dispatchboard.api` | FastAPI app: REST, problem+json errors, request IDs, JSON logs, SSE, static UI |
| `dispatchboard.web` | The UI: plain HTML, CSS and JavaScript, no build step |
| `dispatchboard.client` | httpx-based SDK used by the CLI, the MCP server and the simulator |
| `dispatchboard.types` | `TypedDict`s for the SDK's responses, kept in sync with the API models by a test |
| `dispatchboard.cli` | The `dispatch` command |
| `dispatchboard.mcp_server` | stdio MCP server with the worker tools |
| `dispatchboard.evals` | Per-agent metrics computed from the event log only |
| `dispatchboard.seed` | Discrete-event simulation of six agents and a reviewing manager, driven through the service |
| `dispatchboard.sim` | The chaos scenario (agent processes), the strict replay checker and the fencing on/off comparison |

Dependencies point inwards: `api`, `cli`, `seed` and `sim` depend on `service`. `service` depends
only on the `storage.base` protocols, `models`, `acceptance` and `clock`. `evals` and
`sim.invariants` depend only on event data.

## Data model

```mermaid
erDiagram
  tasks ||--|{ brief_revisions : "has (append-only)"
  tasks ||--|{ events : "has (append-only)"
  tasks {
    int id PK
    text status "queued|running|blocked|done|failed"
    int priority
    json labels
    int current_revision FK "deferred FK to brief_revisions"
    int generation "fencing token, never decreases"
    text lease_owner "NULL when no lease"
    text lease_expires_at "NULL when no lease"
    text generation_holder "who holds/held the newest generation"
    int progress
    int claimed_revision "brief revision the newest grant is bound to"
    text claimed_sha256
    text acceptance "review | trusted:<name> | evidence:<id> | NULL"
    text review_state "accepted | rejected | NULL"
  }
  brief_revisions {
    int task_id PK
    int revision PK "1, 2, 3 ... strictly sequential"
    text title
    text body
    text sha256 "of title + LF + body, CRLF normalized"
    text created_by
    text created_at
  }
  events {
    int id PK "monotonic"
    int task_id
    text ts
    text actor
    text type
    json data
  }
```

Two more tables: `board_meta` (written by migration 0002 together with `PRAGMA application_id`,
so the CLI can tell its own files from anything else; it also holds the event-format boundaries of
migration 0007) and `idempotency_keys` (actor, key, request hash and outcome of every keyed
command). `schema_migrations` records each applied migration with the sha256 of its file
(migration 0009); an edited released migration is refused on open.


Rules enforced by the database itself (migrations `0001` to `0003`; `recursive_triggers` is on
for every connection, so REPLACE conflict resolution cannot bypass them):

- `brief_revisions`: `BEFORE UPDATE` and `BEFORE DELETE` triggers raise; a `BEFORE INSERT` trigger
  rejects any revision number other than max + 1.
- `events` and `idempotency_keys`: `BEFORE UPDATE` and `BEFORE DELETE` triggers raise.
- `tasks`: cannot be deleted; `generation` cannot decrease; `lease_owner` and `lease_expires_at`
  are both NULL or both set.
- `tasks.(id, current_revision)` references `brief_revisions` through a **deferred** foreign key, so
  a task row can never be committed without the revision it points at.

Timestamps are stored as fixed-width `YYYY-MM-DDTHH:MM:SS.ffffffZ` text, so string order equals time
order and the reaper's `lease_expires_at <= ?` scan can use an index.

## Write path

Every mutation of a task follows the same shape (`DispatchService._write_task`):

1. `BEGIN IMMEDIATE` takes SQLite's write lock up front. A concurrent writer, in any process, waits
   up to `busy_timeout` (30 s).
2. Load the task (on a row-locking store this is where the row lock is taken), and **only then**
   take the timestamp from the unit of work (`uow.now()`).
3. Observe expiry: if the lease has expired, append `lease_expired`, clear the lease and apply the
   expiry policy (`requeue` puts a running task back to queued, `block` marks it blocked).
4. Decide. A rejection (`claim_rejected` or `fence_rejected`) is appended as an event and returned
   as a value.
5. `COMMIT`, then raise the rejection to the caller (HTTP 409) if there was one.

Taking the time after the lock matters: a request that waited 5 seconds for the lock must not make
a lease decision with a timestamp from 5 seconds ago.

## Lease and fencing rules

| Operation | Live lease held by caller, current generation | Live lease held by someone else | No live lease |
|---|---|---|---|
| `claim` | rejected (`held_by_you`) | rejected (`held_by_other`) | granted, generation + 1, bound to the current revision (done/failed need `force`, managers only) |
| `renew`, `release`, `ack`, status report, progress | allowed | fenced (`not_lease_holder`) | fenced (`lease_expired` or `no_lease`) |
| status `done` | allowed if the grant is bound to the current revision, else `stale_revision` | fenced | fenced |
| artifact | allowed | fenced | accepted only from the holder of the newest generation, with that generation |
| note | allowed | fenced | accepted without a generation (a comment), or as for artifacts |
| any write with a stale or missing generation while a lease is live | fenced (`stale_generation`, `missing_generation`) | fenced | n/a |
| `force_takeover` (manager) | evicts, generation + 1 | evicts, generation + 1 | grants, generation + 1 |

Managers may add notes without a generation even while someone holds the lease. Reaching `done` or
`failed` releases the lease and appends `released`. Reopening a task (manager revision with
`reopen`, or a rejected review) revokes the holder of the newest generation with a `revoked`
event, so the previous holder's token stops working for every kind of write. That includes a task
that expiry already requeued.

```mermaid
sequenceDiagram
  participant A as Agent A (paused)
  participant S as Board
  participant B as Agent B
  A->>S: claim(task 7)
  S-->>A: generation 1, lease 2 s
  Note over A: GC pause, 5 s, no renewals
  B->>S: claim(task 7)
  Note over S: lease expired: append lease_expired, requeue
  S-->>B: generation 2
  B->>S: report done (generation 2)
  S-->>B: 200 done, lease released
  A->>S: report done (generation 1)
  Note over S: stale token: append fence_rejected, change nothing else
  S-->>A: 409 fence-rejected (current generation 2)
```

## Read path and live updates

Reads take no write lock; WAL lets them run while a writer commits. Composite reads (task detail,
a page and its total, the board) run inside one read transaction, so they come from one snapshot,
and they return the event `cursor` of that snapshot. History is paginated: task detail carries the
newest 100 events, `/events` and `/revisions` page through the rest.

`/events/stream` is Server-Sent Events. It tails the event log by id (`id > last`), so it works
when writers live in other processes, and it starts after the larger of `?after=` and
`Last-Event-ID`. The UI loads a view, subscribes from the view's cursor with `fetch()` and an
`Authorization` header (the token never appears in a URL), refetches the affected view at most
once per interval while events arrive, and runs lease countdowns locally from `lease.expires_at`
and the server time offset.

## Background work

- **Reaper**: a thread started in the app lifespan calls `reap_expired()` every
  `DISPATCH_REAPER_INTERVAL` seconds (default 2). Each expired lease is handled in its own
  transaction with the same `_observe_expiry` code as the request path, so whichever runs first
  writes the single `lease_expired` event. A task that fails is logged with its id and skipped.
  Shutdown joins the thread (and the demo crew) before closing the database.
- **Demo crew** (`serve --demo` only): a thread runs the same agent generators as the seeded history
  against the real clock with compressed durations.

## Evaluation and simulation

- `evals.compute_metrics(events, legacy_through=repo.event_formats().second_through)` folds the
  event log into per-agent metrics, in three groups:
  operational (from worker reports), verified (manager reviews and trusted checks) and evidence
  presence (log-based checks, never counted as verified). It never reads the
  `tasks` table. The legacy boundary is required: verdicts on completions up to that event id
  count as legacy, never verified (0 only for a log the current release wrote from the start).
- `sim.invariants.check_invariants(events, managers=..., snapshots=...)` is a strict replay state
  machine, independent of `service.py`: required fields per event type, transitions from the
  replayed state, actor and role checks, required companion events, and a comparison with the
  stored task rows. It runs after every hypothesis step, after the seeded history in tests, after
  the race tests and at the end of `dispatch simulate`. `tests/test_invariants.py` builds one valid
  history with the real service and mutates it one field or event at a time.
- `sim.compare` runs the paused-worker script twice on private in-memory databases, with and
  without fencing, for `dispatch simulate --compare`.
