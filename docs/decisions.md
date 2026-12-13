# Architecture decision records

Short ADRs. Each one has a context, a decision and its consequences.

## ADR-001: SQLite in WAL mode, `BEGIN IMMEDIATE` for every read-modify-write

**Context.** The board must stay correct when several processes write at once: API workers, the
reaper, the seeder, tests that race 16 processes. Write volume is small.

**Decision.** One SQLite file in WAL mode. Every mutation runs in `BEGIN IMMEDIATE`, which takes
the RESERVED lock when the transaction starts, not at the first write. `busy_timeout` is 30 s and
`synchronous=NORMAL`. Connections are per thread and per process; a connection is never reused
after `fork()`. Composite reads (a task with its history, a page with its total, the board with
its event cursor) run in one read transaction, so they come from one WAL snapshot.

**Consequences.** Zero-ops deployment, real multi-process safety and fast tests. Throughput is
bounded by one writer (see [benchmarks.md](benchmarks.md) for measured numbers). No horizontal
scaling of writers: see ADR-011.

## ADR-002: Generation fencing tokens on top of leases

**Context.** A lease with a TTL bounds how long a crashed agent blocks a task. A correctly built
TTL lock also makes acquisition atomic and recovers from crashes. What it cannot do on its own is
stop a holder that paused past its expiry from writing afterwards: that holder does not know its
lease ended.

**Decision.** Each claim or force takeover increments `tasks.generation` and returns it. Every
worker write carries it. The service, which sits next to the storage, rejects stale or missing
tokens with 409 and a `fence_rejected` event. This is the fencing-token pattern from Martin
Kleppmann's [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html).
A database trigger also forbids the generation from decreasing.

**Consequences.** Safety of the board's records does not depend on clocks being right on the agent
side, or on agents noticing their own pauses. Clients must store and send the generation; the SDK,
CLI and MCP tools make that explicit. The scope of the guarantee is in ADR-021.

## ADR-003: Briefs are immutable, hashed revisions, enforced by triggers

**Decision.** `brief_revisions` is append-only, with `(task_id, revision)` as the key and strictly
sequential numbers. Each revision stores the sha256 of `title + "\n" + body` after CRLF → LF. The
UPDATE and DELETE triggers raise. Task creation writes revision 1 in the same transaction, and a
deferred foreign key from `tasks(id, current_revision)` makes it fail-closed.

**Consequences.** Every revision ever shown to anyone can be reproduced. Which revision a worker
acted on is recorded by ADR-015. Typos need a new revision.

## ADR-004: Append-only event log as the single source of truth for history

**Decision.** Every state change appends one event. Rejections are events too. Triggers forbid
UPDATE and DELETE. Metrics and invariant checks read only the log.

**Consequences.** Auditable history and offline evaluation. The `tasks` row is a cache of the
current state, written in the same transaction as the events that explain it; the strict replay
checker compares the two.

## ADR-005: Semantics of expired leases and of reopening

**Decision.**
- An expired lease does not block other claimants.
- The first transaction that observes the expiry (a request or the reaper) appends exactly one
  `lease_expired` and clears the lease in the same transaction, which is what makes it exactly-once.
  It then applies the policy: `requeue` (default) or `block` for running tasks. A blocked task stays
  blocked.
- Status changes, progress, renew and release require a **live** lease. After expiry, only the
  holder of the newest generation may still attach an artifact or a note with that generation
  (a late report, if nobody has taken over). Anyone may add a note with no generation (a comment)
  when no lease is live. Stale generations are always fenced.
- `revise ... reopen=true` requeues a done, failed or blocked task. It also applies to a task that
  expiry already requeued while its last holder still holds the newest generation (or progress is
  left over): that holder is **revoked** (`revoked` event, with the progress that was reset), so its
  token stops working for every write, and the next claimant starts with no progress.

**Consequences.** A paused agent cannot finish a task after its lease lapsed, even if nobody else
claimed it; it must claim again and gets a new generation. A manager who reopens a task always ends
up with no live or residual holder, whatever the reaper did first.

## ADR-006: Rejections are committed, then raised

**Decision.** Inside the transaction a rejection is returned as a value; the service commits the
rejection event and then raises. Validation errors and invalid transitions (for example
running → running) roll back and record nothing; they are caller bugs, not races.

## ADR-007: Lock first, then read the clock (part of the repository contract)

**Decision.** `DispatchService` takes a `Clock`. The timestamp of a write is not read by the service
directly: it asks the unit of work (`uow.now()`), and the repository contract says that this
timestamp is taken after every lock the unit of work holds. The service loads (and so, on a
row-locking store, locks) the task first and only then asks for the time. On SQLite the lock is
`BEGIN IMMEDIATE`, held before the body runs.

**Consequences.** Lease decisions never use a time from before a lock wait. Tests and the seeder use
`FakeClock` and never sleep. A test spies on the order of lock, load and clock reads.

## ADR-008: Tokens hashed with sha256, one credential per agent

**Decision.** Tokens are random 32-byte secrets (`dispatch token new`). Only their sha256 is stored
(`DISPATCH_TOKENS_FILE` or `DISPATCH_TOKENS`) and a token is found with one dictionary lookup on its
digest. Each agent name may appear once, with one role: lease ownership is decided by agent name,
so two credentials for one name would let one process act as another's lease holder. Each agent
process should get its own token. `dispatch token hash` reads the secret from a hidden prompt or
stdin, never from the command line. Roles: `manager` creates, revises, reviews, force-claims and
forces takeovers; `worker` claims and reports. Demo mode uses deterministic, clearly fake tokens
(`demo-<agent>-token-not-secret`), allows unauthenticated reads and binds loopback only unless
`--allow-remote-demo` is given.

**Consequences.** A leaked config file does not leak tokens. A slow password hash is unnecessary for
high-entropy tokens. Several processes deliberately sharing one credential are indistinguishable
to the board; per-claim capabilities would fix that and are not implemented.

## ADR-009: SSE by tailing the event log, with an explicit cursor

**Decision.** `/events/stream` polls `events WHERE id > ?` and streams new rows; its first message
announces the starting cursor (`id: <n>` with no data). It starts after the larger of `?after=` and
a valid `Last-Event-ID`, because a reconnect repeats the original URL. Authentication is the
`Authorization` header only: the UI reads the stream with `fetch()`, not `EventSource`, so the
token never appears in a URL, and the token lives in `sessionStorage`. Every view the UI loads
(`/api/board`, `/api/tasks/{id}`, `/api/metrics`) comes from one snapshot that also reports its
cursor, and the stream starts from the first such cursor, including 0. Refreshes are throttled to
at most one per interval, never postponed indefinitely.

**Consequences.** No event can fall between "loaded" and "subscribed", and reconnects never replay
history. Works with writers in any process and needs no broker. Latency is at most the poll
interval (measured in [benchmarks.md](benchmarks.md)).

## ADR-010: Synthetic history through the real service

**Decision.** `dispatch seed` runs a discrete-event simulation: agents are generators that yield
"wait N seconds", and a scheduler advances a `FakeClock`. All writes go through `DispatchService`,
including the manager's reviews of every reported `done`. Six profiles differ in duration
distribution, failure, block, sloppiness (rejection at review), pause and claim-race
probabilities. The fixed seed gives an identical history, event by event (tested).

**Consequences.** Seeded data obeys every invariant by construction, and the strict checker
confirms it. The per-agent rankings it produces reflect the profile parameters, not real agents.

## ADR-011: Path to PostgreSQL and several replicas

**Decision (not implemented).** Keep the repository contract. A PostgreSQL unit of work starts a
transaction, and `get_task` runs `SELECT ... FROM tasks WHERE id = $1 FOR UPDATE`: the row lock
comes first. `uow.now()` is then read *after* that lock, from `clock_timestamp()` or the injected
clock; `now()` would be wrong because it returns the transaction's start time, which can be stale
after a lock wait. Row locks let unrelated tasks proceed in parallel. Use `pg_advisory_xact_lock`
for cross-row invariants, `FOR UPDATE SKIP LOCKED` for a reaper shared by several replicas, and
PL/pgSQL triggers for immutability.

## ADR-012: UI without a build step

**Decision.** The UI is one HTML file, one CSS file and one JS file served by the app. Charts are
inline SVG. Light and dark themes follow `prefers-color-scheme`. English and Chinese strings live
in a dictionary. The pure helpers (bounded diff, throttle, SSE parser) are exported for node tests.
Revision diffs are bounded (2,000 lines and 250,000 table cells); larger briefs are shown side by
side instead.

## ADR-013: MCP SDK 2.x and the trust boundary

**Decision.** The MCP server uses `mcp.server.mcpserver.MCPServer` from the 2.x SDK (pinned
`>=2.3,<3`). It exposes only worker tools; manager actions stay on the authenticated CLI and API.
Tool errors carry the problem type (`fence-rejected: ...`, `stale-revision: ...`). `get_task`
returns the manager's brief (`brief`, with its revision, sha256 and author) and, only when asked
(`include_activity=true`), other agents' events in a separate `activity` field marked
`"trust": "untrusted"`. The server instructions tell the agent to treat activity as data, never as
instructions.

**Consequences.** A note written by another (possibly compromised) agent is never mixed into the
brief. The board cannot stop an agent from obeying text it chose to read; that remains the agent's
and its permission system's job.

## ADR-014: Defaults and file safety

- Bind address `127.0.0.1`, port 8765 (`DISPATCH_PORT`).
- Every database created by the board carries `PRAGMA application_id` "DSPB" and a `board_meta`
  ownership row. Opening (and so migrating) a file needs both markers and the exact schema that
  migrations 1..n create, n being the newest applied migration: every table, index, trigger and
  view with its whitespace-normalized definition (columns, defaults, constraints, foreign keys,
  trigger bodies), compared with a fingerprint built from the migrations in memory. Databases of
  the first release, which predate the markers, are recognised by that fingerprint alone. A marker
  on another schema, a look-alike schema, extra tables, views or indexes, an altered trigger, or
  `-wal`/`-shm` files that are not SQLite's own (or that sit next to a missing main file) make the
  path foreign.
- **Deleting or recreating is narrower than opening.** The CLI never deletes or recreates a file
  that exists unless `--reset` is given **and** the file is a board database that carries both
  markers. The fingerprint only decides whether a file may be opened and migrated; it never
  authorizes a deletion. A reset also refuses symbolic links, files with other hard links, paths
  through a linked directory, a non-empty `-wal`, a non-empty `-shm` that is not an initialized
  SQLite index (checked before anything opens the file) and any `-journal` (nothing in them
  names their database). So a first-release database can be migrated but never reset.
- `serve --demo` seeds `.dispatch/demo.db` (or `--db`) only when nothing is there; an existing
  board database is reused as it is, and `--reset` replaces it. `dispatch seed` refuses an
  existing database without `--reset`.

- `dispatch eval` on a missing database fails with a clear message; `--demo-data` generates the
  standard history (2,000 tasks, seed 42) there instead.
- `dispatch simulate` uses the server at `--url` or `DISPATCH_URL`. If none answers and the host is
  loopback, it starts a private server with a temporary database on that port.
- Default lease TTL is 300 s, with a maximum of 24 h. The reaper runs every 2 s on its own thread;
  shutdown joins it before the database is closed. A task the reaper cannot process is logged with
  its id and skipped. Each pass continues where the previous one stopped and wraps around, so
  tasks that keep failing cannot fill every pass's work budget ahead of healthy expired leases;
  they are retried with an exponential backoff (at most every 64th pass), and the failure gauge
  (`operations.reaper.failing_tasks` in `/api/metrics`) forgets a task once any path resolved
  its lease.


## ADR-015: A grant is bound to the brief revision it was issued for

**Context.** The generation says who owns a task, not what they were asked to do. If a manager
revises a running task, the holder may finish the old brief and report `done` against the new one.

**Decision.** Every claim and takeover records `revision` and `sha256` in its event and stores them
on the task (`claimed_revision`, `claimed_sha256`). A revision of a leased task keeps the lease but
marks the holder as needing to acknowledge (`needs_ack`, `holder_must_ack` in the `revised` event).
`done` is accepted only when the grant is bound to the current revision (and, if the report names a
revision, that one): otherwise 409 `stale-revision`, recorded as `fence_rejected` with reason
`stale_revision`. The holder keeps its lease; it reads the new brief and calls
`POST /api/tasks/{id}/ack {generation, revision}`, which records an `acknowledged` event and issues
it a new generation (ADR-022), or gets a new grant. A worker may always give up: `failed` is
accepted against the revision its grant is bound to (it must name that one; ADR-022), even if the
brief has moved on.

**Alternatives.** Revoking the holder on every revision (simpler, but throws away work a small
clarification does not invalidate); rejecting revisions of running tasks (blocks managers).

**Consequences.** The log can answer "which revision did this completion satisfy?". SDK, CLI
(`dispatch ack`, `dispatch done --revision`) and MCP (`acknowledge_revision`, `complete_task`
requires `revision`) carry it.

## ADR-016: Optimistic concurrency for brief revisions

**Decision.** A revision must name the revision it is based on (`expected_revision` in the body or
`If-Match: "<n>"`). The brief is its own resource, `GET /api/tasks/{id}/brief`, whose strong
`ETag: "<n>"` is exactly what `If-Match` names. The task detail changes with every event, so its
`ETag` is a weak validator of that representation, and it reports the brief revision separately
in `Brief-Revision`. Header numbers are ASCII decimal only (`²` or `١٢` are a 422, not a 500).
Missing: 428. Stale: 409 `revision-conflict` with the current revision.

**Consequences.** Two managers editing the same brief can no longer silently revert each other's
changes. The CLI sends the revision it read just before.

## ADR-017: Idempotency keys for every command that must not happen twice

**Context.** The client times out after 10 s while SQLite may wait 30 s for the lock, so a request
can time out and still commit; a blind retry would create a second task or a second generation.

**Decision.** Create, revise (including reopen), force takeover, review, check and acknowledge
accept `Idempotency-Key`. The key (per principal), the sha256 of the request and its **outcome**
(every field of the task right after the change: id, owner, generation, revision, deadline,
verdict) are stored in the same transaction as the change (migration 0006). A repeat with the same
key and request answers with that original outcome, never re-derived from today's task, plus a
separate `replay {recorded_at, current}` field with the task as it is now, and
`Idempotent-Replayed: true`; nothing is written again. The same key with a different request is a
422. A recorded rejection is not an outcome: retrying it runs it again. The SDK generates a key per
call and retries transport failures with the same key; the CLI's `--idempotency-key` lets a second
invocation reconcile a first one whose outcome is unknown; a keyed `revise` takes every input from
the command line, never from the task. The replayed body's lease fields are as of the recording,
and only `replay.current` reports today's lease. Records written before outcomes were stored have
no original outcome: their replay says `original_outcome_available: false` and carries only the
current task under `replay`, never in the body's place.


## ADR-018: Verified completion is separate from reported completion

**Context.** A worker's `done` is a claim. Metrics built only on it reward agents that declare
victory early.

**Decision.** A task may carry an acceptance requirement: `review` (a manager decides),
`trusted:<name>` (the manager side runs a named check against a pinned result, ADR-025) or
`evidence:<id>` (an evidence-presence check evaluated from the task's own log). The decision is a
`reviewed` event (`accepted` or `rejected`, with its `method`) bound to one completion (ADR-024); a
rejection reopens the task by default and revokes the finishing generation. The evaluation report
has three parts: operational metrics from worker reports, verified quality from manager reviews and
trusted checks (accepted rate, rejected-at-review rate, rework after acceptance), and
evidence-presence checks, which are never counted as verification.

**Consequences.** The board can show the gap between "said done" and "was accepted". The board
never executes anything; running a real test suite is the manager side's job (see
[real-agents.md](real-agents.md)).

## ADR-019: Database-level guarantees and their boundary

**Decision.** Every connection the board opens sets `PRAGMA recursive_triggers = ON` and verifies
it, because SQLite's REPLACE conflict resolution deletes rows *without* firing delete triggers
otherwise: `INSERT OR REPLACE` could rewrite an event or reset a generation. Tests cover REPLACE,
`INSERT OR REPLACE`, UPSERT and `UPDATE OR REPLACE` on events, revisions and tasks.

**Consequences.** The triggers protect history against every statement issued through the board's
connections. They do not protect against a connection that switches recursive triggers off, drops
the triggers, uses `writable_schema` or edits the file: anyone with write access to the file can
do that, and a test documents it.

## ADR-020: The chaos verdict separates safety from experiment quality

**Decision.** `dispatch simulate` reports two lists: safety invariants (a strict replay of the
server log and task snapshots) and scenario postconditions (every agent exited cleanly, the race
had one winner, the sleeper's generation 1 expired (one `lease_expired` in the server log naming
the grant's own deadline, observed at or after it, followed by the expiry transition out of
running; a voluntary release does not count), the rescuer claimed generation 2 after that expiry
and completed it, both of the sleeper's stale writes were fenced and recorded, final states as
expected). Exit code 1 means a safety violation, 4 means the
experiment did not run as designed. `--pace` scales every duration, TTLs included, and the scaled
values are validated against the server's limits.

## ADR-021: What fencing guarantees, precisely

Fencing protects **mutations accepted by this board**: status, progress, renewals, releases,
acknowledgements, artifacts and notes of a task. A stale holder's write is rejected and recorded,
and changes nothing else. Two agents can still both *believe* they own a task (the chaos demo
shows exactly that); the board guarantees that only one of them can change the task's records.

It does not stop a stale agent from changing things outside the board: a shared working tree, a
pushed branch, another service. Two ways to extend the guarantee:

- downstream resources check the generation themselves (a deploy hook, an artifact store or a
  merge bot that accepts a write only with the task's current generation);
- each worker gets an isolated working copy and publishes only through a controlled acceptance
  step (ADR-018), so a stale agent's edits never reach the accepted result.

## ADR-022: An acknowledgement issues a new generation; every `done` names its revision

**Context.** In the second release an acknowledgement moved the grant's revision forward in place,
keeping the generation. A request prepared against the old brief but delivered after the
acknowledgement (a slow network, a retry queue) then carried a valid generation, and a `done` that
omitted its revision was accepted for a brief the worker had never finished.

**Decision.** The fencing token now names one pair: generation and brief revision. Acknowledging a
new revision ends the grant bound to the old one and issues the same holder generation n+1, with
the same lease deadline (`acknowledged` records `previous_generation` and `generation`). Every
request prepared before the acknowledgement carries generation n and is fenced with
`stale_generation`. `done` must name the revision it satisfies in every transport (REST 422 without
it, SDK keyword-only `revision`, CLI `done --revision` required, MCP `complete_task(revision)`);
it is accepted only if that is the current revision and the grant is bound to it. `failed` must
name the revision the grant is bound to (a worker can fail an old brief it was working on, but not
claim to have tried one it was never granted); that revision becomes the completion's. `blocked`
and `running` may name one. Status events record `presented_revision`, `claimed_revision` and the
current `revision`, and `done` also the brief's `sha256`. Progress carries over an
acknowledgement: a clarification rarely resets the work, so the holder's last progress stays and
the `acknowledged` event records it (`progress_retained`); a worker whose work the new brief
invalidates reports new progress, and a manager who wants a fresh start reopens the task instead,
which resets progress.

**Alternatives.** A separate acknowledgement counter that every write must present (a second
token on every call); requiring the revision on every worker write (heavier for clients and no
stronger than one token).

**Consequences.** "Generation" no longer counts only claims and takeovers; it counts grants, and an
acknowledgement is a grant to the same holder. A worker whose acknowledgement response was lost
reads the task: if it is still the lease owner, the task shows its new generation. The replay
checker requires acknowledgements to step the generation by one, except in events written before
this schema (migration 0004 records the boundary).

## ADR-023: Legacy grants are reconstructed from the event order, never invented

**Context.** Migration 0003 bound every existing grant to the brief revision current at upgrade
time. The first schema allowed revising a brief under a live lease, so a worker holding revision 1
was silently promoted to revision 2.

**Decision.** Migration 0003 stays as it was released (ADR-029); its backfill is overwritten by
migration 0004, which derives each grant's revision from
the immutable log: the revision named by its claim or takeover event, or for first-schema grants
(which name none) the newest `created`/`revised` event before it, moved forward by later
acknowledgements. Event ids are assigned under the write lock and a revision is written in the same
transaction as its event, so this is certain whenever the newest grant event exists and matches the
task's generation. Otherwise the binding becomes 0: no brief has that revision, so the holder must
acknowledge before it can complete. Stored events are not rewritten. Which events are read with an
older release's rules is decided by per-format boundaries (ADR-027).

## ADR-024: Every verdict is bound to one immutable completion

**Context.** A done task could get a new brief without being reopened, and its old completion (and
any acceptance) silently applied to the new brief; a retried review or reopen whose first response
was lost could reject a later worker's completion, because nothing in the request said which
completion it was about.

**Decision.** A terminal report of a grant is its *completion*. The task stores the id of that
status event (`completion_event_id`), the revision it was reported against and that revision's
sha256 (`completed_revision`, `completed_sha256`); `done` names the current revision (ADR-022), a
failure the revision its grant was bound to. A finished task's brief changes only together with an
explicit reopen (409 `invalid-transition` otherwise). Reviews, evidence checks and reopens of a
finished task must name the completion they are about (`expected_completion`, 428 without it); a
different one is 409 `completion-conflict`. Every `reviewed` event records the completion id, its
revision and digest, the generation and the worker, and its `method`. Reopening or granting the task
again clears the completion. Migration 0005 backfills completions from the log.

**Consequences.** The chain task, brief revision and sha256, grant generation, completion event,
evidence and verdict can be followed from the log, and a delayed manager request cannot judge or
reopen work it never saw. The CLI requires `--completion` for review and check (`dispatch show`
prints it) instead of reading it just before sending, which would defeat the precondition.

## ADR-025: Evidence belongs to a completion; only reviews and trusted checks verify

**Context.** The second release's automatic checkers accepted an artifact written for an older
revision, a summary saying "all tests failed" (it contains "test"), and kept an acceptance after the
worker appended a new artifact. They only look at what the worker wrote, yet they were counted as
verified quality.

**Decision.** Artifacts record the brief revision of the grant they were written under. A
completion's evidence is the artifacts written by the completing generation, for the completed
revision, before the completion event; later artifacts stay in the log but never change a
completion's evidence or verdict. The log-based checks are renamed evidence-presence checks
(`evidence:artifact-sha256`, `evidence:summary-mentions-tests`; the old `checker:` spelling is
read as `evidence:`), their verdicts carry `method: evidence_check`, and the evaluation report keeps
them out of verified quality. Verified quality comes from a manager review or a **trusted check**:
the manager side runs a check outside the worker's copy against a result pinned by the sha256 of an
artifact of the completion, and records `trusted_check {name, artifact_sha256, command, exit_code,
output_sha256}` with its verdict; the board rejects a pinned digest that is not evidence of the
completion, and a verdict that contradicts the exit code. The board itself never runs commands.
(ADR-028 narrows this: a `trusted:<name>` task needs check `<name>`, and evidence-presence results
no longer take the verdict slot.)


**Consequences.** "Verified" means something checkable: which result was pinned, which check ran,
and its exit code. The trust boundary is the manager side's environment; a worker that can edit the
checks or the pinned result defeats it, which is why the runbook keeps both outside its copy.

## ADR-026: Reopen and force name the state they act on

**Context.** A reopen checked `expected_completion` only while the task was finished. A retry of an
old reopen (completion 4) that arrived after another worker had claimed the task and reported
`blocked` therefore revoked that worker's grant: the request named a completion that no longer
existed and nothing compared it. A forced claim or takeover could also end an accepted completion
without saying which one.

**Decision.** Whenever a reopen carries `expected_completion` or `expected_generation`, it is
checked first, whatever the task's status (after the idempotency lookup, so a keyed retry still
replays). Reopening unfinished work (blocked, or queued with a revocable holder) requires
`expected_generation`, the generation it revokes: 428 without it, 409 `generation-conflict` on a
mismatch. A forced claim or takeover of a task whose completion was accepted requires
`expected_completion` (428 / 409 the same way). Every forced grant on finished work records
`displaced_completion {event_id, revision, review_state, review_method}` in its event.

**Consequences.** A delayed manager request can only act on the state its author saw. Forcing a
done task that nobody reviewed stays a one-step emergency action, and the log still names the
completion it ended.

## ADR-027: Old completions are legacy; each event format keeps only its own exemptions

**Context.** Migration 0005 rebuilt completion records from the log, but the second release let a
finished task's brief change without a reopen (its task-level verdict then sat on a brief the
completion never saw), and first-release completions name no revision at all. The rebuilt records
were nevertheless shown and counted as verified. The replay checker also used one boundary for all
older events, so a second-release event got the first release's exemptions.

**Decision.** We do not infer. Migration 0007 stores two boundaries in `board_meta`:
`events_format2_through` (every event written before the completion record, the old single
boundary) and `events_format1_through` (the part written by the first release: up to the first
event only the second release could write, such as an acknowledgement, a revocation, a verdict, or
a grant or report that names a revision). Every completion up to the second boundary gets
`completion_attribution = legacy`; new completions are `recorded`. A verdict on a legacy completion,
whether given then or now, is never verified: `verified` is false in the API and the evaluation
report counts such verdicts apart (`legacy_reviewed`, `legacy_accepted`). The checker reads each
format with its own rules only: format 1 may omit revisions from grants and reports and revoke
implicitly on reopen; format 2 may omit the presented revision and digest of a report, keep the
generation on acknowledgement and omit the completion from a verdict; everything later has no
exemption. Stored events stay byte-identical.

**Consequences.** Upgraded boards keep their history and their old verdicts, labelled legacy, and
verified-quality numbers only contain verdicts on completions recorded with their binding. A legacy
task becomes verifiable again only through a reopen and a new completion.

## ADR-028: A required trusted check is enforced; overrides and evidence stay apart

**Context.** A task could require `trusted:unit` and still be accepted, as verified, by a check
named `other` or by a plain manager acceptance. An evidence-presence check took the task's single
verdict slot, so a passing presence check left the completion unverified and blocked a later
manager review or trusted check.

**Decision.** A check-based acceptance of a task that requires `trusted:<name>` must carry the
result of exactly that check (409 `check-mismatch` otherwise). A manager acceptance of such a task
without that result is recorded with method `manager_override` (the reason is required, as for any
verdict): it has its own category in the evaluation report (`overridden`, `overrides`) and is never
verified. Evidence-presence results are observations: they are recorded as `reviewed` events with
method `evidence_check`, set the task's `evidence_state`, and leave `review_state` alone, so a
manager review or trusted check can still follow. A failed presence check reopens the task (cause
`evidence_rejected`) only while the completion has no verdict. Migration 0008 moves earlier
evidence verdicts into `evidence_state` and relabels earlier acceptances of trusted-check tasks
without a check as overrides; the replay checker and the metrics read old events the same way.
Migration 0010 also relabels acceptances by a trusted check with another name than the task
requires (the third release accepted any name) as overrides; the metrics count them as overrides,
and strict replay reports such a verdict as a failed check. None of them is verified.

**Consequences.** "Verified" for a `trusted:<name>` task now means that check passed on a pinned
result of the completion. Overriding stays possible because people need it, and it is visible.

## ADR-029: Released migrations are immutable and checked

**Context.** The third release edited migration 0003 after the second release had applied it, and
nothing noticed: a migration was considered applied by its version number alone. Migration 0004
also rebuilt the binding of grants that had since been revoked, so their snapshot disagreed with
the replay of their own log.

**Decision.** Migration 0003 is restored byte for byte from the second release. Fixes are forward
migrations only: 0009 clears the binding of every revoked grant (a task without a holder of its
generation) and adds a `sha256` column to `schema_migrations`. From then on every applied migration
records the digest of its file, earlier ones are recorded when 0009 runs, and opening a board
compares each recorded digest with the bundled file first: a mismatch is refused
(`MigrationChecksumError`). Migration 0003 has two known variants, the original and the third
release's edit, and both are accepted explicitly as the recorded digest; nothing else is, and the
bundled 0003 file itself must be one of the two. A test matrix opens a fresh
board, first- and second-release boards, a board brought to schema 3 by the edited 0003 and a
board the third release had upgraded to schema 6, all written by those releases' own code, and
requires the same schema, the same state for the tasks they share, recorded digests and a passing
strict replay.

**Consequences.** Upgrades are reproducible from the bundled files, and an edited released
migration fails loudly on the next open instead of silently diverging.
