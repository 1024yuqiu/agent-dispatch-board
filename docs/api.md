# HTTP API

The live OpenAPI document is at `/openapi.json`, with an interactive UI at `/docs`. This page
summarizes the contract.

## Authentication

`Authorization: Bearer <token>` on every request, including the event stream. Tokens never go in
URLs. Each token maps to one agent name and one role (`manager` or `worker`); give every agent
process its own token. Reads also need a token unless the server runs with `--public-read` (demo
mode does).

## Errors (problem+json)

Every error is `application/problem+json`, following RFC 9457:

```json
{
  "type": "/problems/fence-rejected",
  "title": "Write fenced",
  "status": 409,
  "detail": "status:done on task 7 fenced: stale generation (presented generation 1, current 2)",
  "request_id": "3f0c4c7e9d0a4b55a1f0f4b8f0e6f2a1",
  "task_id": 7,
  "reason": "stale_generation",
  "presented_generation": 1,
  "current_generation": 2,
  "holder": "agent-b"
}
```

| Type | Status | When |
|---|---|---|
| `/problems/unauthorized` | 401 | missing or unknown token |
| `/problems/forbidden` | 403 | a worker tried a manager action |
| `/problems/not-found` | 404 | unknown task |
| `/problems/validation-failed` | 422 | bad input, including numbers outside the signed 64-bit range (`errors` lists the fields) |
| `/problems/idempotency-key-reused` | 422 | an `Idempotency-Key` was already used for a different request |
| `/problems/precondition-required` | 428 | a revision without `expected_revision` / `If-Match` |
| `/problems/claim-rejected` | 409 | `reason`: `held_by_other`, `held_by_you`, `terminal_status` |
| `/problems/fence-rejected` | 409 | you no longer own the task. `reason`: `stale_generation`, `missing_generation`, `not_lease_holder`, `lease_expired`, `no_lease` |
| `/problems/stale-revision` | 409 | you still own the task, but the brief changed: read it and acknowledge it. `reason`: `stale_revision`, plus `claimed_revision`, `current_revision` |
| `/problems/revision-conflict` | 409 | a revision based on an old revision (`current_revision`, `expected_revision`) |
| `/problems/invalid-transition` | 409 | e.g. reopening a running task, running → running, reviewing a task that is not done |
| `/problems/not-ready` | 503 | from `/readyz`; the detail is generic, the cause is logged |

Every response carries `X-Request-ID`. A safe incoming value is echoed; otherwise the server
generates one. The ID also appears in the JSON access log.

## Endpoints

| Method and path | Role | Body | Notes |
|---|---|---|---|
| `GET /healthz` | none | | liveness |
| `GET /readyz` | none | | database reachable and migrations applied |
| `GET /api/whoami` | any | | `{agent, role}` |
| `GET /api/config` | none | | demo flag, expiry policy, `min_ttl`, `default_ttl`, `max_ttl` |
| `GET /api/tasks` | read | | filters: `status` (repeatable), `owner`, `created_by`, `label`, `exclude_label`, `q`, `order=updated\|queue\|id`, `limit` (≤ 500), `offset` |
| `POST /api/tasks` | manager | `{title, body, priority, labels, acceptance}` | 201 with `Location`; writes revision 1. Optional `Idempotency-Key` header (see below) |
| `GET /api/board` | read | | one snapshot: every column, the counts and the event `cursor`. `q`, `exclude_label`, `limit` |
| `GET /api/tasks/{id}` | read | | task plus its newest `events` (`events_limit` ≤ 500, `events_before`) and newest `revisions` (`revisions_limit`), the totals, the event `cursor`; a weak `ETag` of this representation and `Brief-Revision: <n>` |
| `GET /api/tasks/{id}/events` | read | | page: `?after=<event id>&limit=` (≤ 500) → `{items, total, next_after}` |
| `GET /api/tasks/{id}/revisions` | read | | page: `?after=<revision>&limit=` |
| `GET /api/tasks/{id}/brief` | read | | the current brief revision; strong `ETag: "<revision>"` for `If-Match` |
| `POST /api/tasks/{id}/revisions` | manager | `{title, body, reopen, expected_revision, expected_completion, expected_generation}` | or `If-Match: "<n>"`. Appends revision n+1; `reopen` requeues done/failed/blocked, or revokes the leftover holder of a requeued task. A done/failed task's brief changes only with `reopen`, which then needs `expected_completion`; reopening blocked or requeued work needs `expected_generation` (428 without, 409 `generation-conflict` on a mismatch). Either precondition, when sent, is checked first whatever the status |
| `POST /api/tasks/{id}/claim` | any | `{ttl_seconds, force, expected_completion}` | binds the grant to the current revision; `force` (managers) claims done/failed; on an accepted completion `force` needs `expected_completion` (428 without it) and the claim event records `displaced_completion` |
| `POST /api/tasks/{id}/renew` | holder | `{generation, ttl_seconds}` | extends to at least now + ttl; never shortens |
| `POST /api/tasks/{id}/ack` | holder | `{generation, revision}` | acknowledge the current brief revision; returns the holder's **new generation** (the old one is fenced from then on) |
| `POST /api/tasks/{id}/report` | holder | one of the report bodies below | fenced |
| `POST /api/tasks/{id}/release` | holder | `{generation, reason}` | running → queued; blocked stays blocked |
| `POST /api/tasks/{id}/force` | manager | `{agent, reason, ttl_seconds, expected_completion}` | evicts the holder, bumps the generation. On a task whose completion was accepted, `expected_completion` is required (428 without it, 409 on a mismatch); the takeover event records `displaced_completion`. Optional `Idempotency-Key` |
| `POST /api/tasks/{id}/review` | manager | `{verdict, reason, reopen, expected_completion, trusted_check}` | verdict on the completion `expected_completion` (428 without it, 409 `completion-conflict` if the task rests on another); a rejection reopens it by default. `trusted_check {name, artifact_sha256, command, exit_code, output_sha256}` records a manager-side check against a pinned artifact of the completion; on a `trusted:<name>` task it must be check `<name>` (409 `check-mismatch`), and an acceptance without it is recorded as `manager_override` (not verified) |
| `POST /api/tasks/{id}/check` | manager | `{reopen, expected_completion}` | evaluates the task's `evidence:<id>` evidence-presence check and records it as an observation (`evidence_state`; `method: evidence_check`, not verification). It does not take the verdict slot; a failure reopens only a completion without a verdict |
| `GET /api/summary` | read | | counts by status and last event id, from one snapshot |
| `GET /api/metrics` | read | | the eval report as JSON (`last_event_id` is its cursor) |
| `GET /events/stream` | read | | SSE, see below |

Tasks carry `completion_attribution`: `recorded` for a completion reported with its revision
binding, `legacy` for one reported before an upgrade from an earlier release (its attribution
cannot be verified). `verified` is true only for an accepted, recorded completion; `/api/metrics`
counts verdicts on legacy completions under `legacy_reviews`, never as verified quality.


Report bodies (`type` is the discriminator):

```json
{"type": "progress", "generation": 3, "percent": 40, "message": "tests pass"}
{"type": "status",   "generation": 3, "status": "done", "revision": 2, "message": "merged"}
{"type": "note",     "generation": 3, "text": "found a related bug"}
{"type": "artifact", "generation": 3, "name": "report.md", "uri": "artifact://...", "sha256": null}
```

Allowed worker status targets are `running`, `blocked`, `done` and `failed`. Use `release` to
requeue. `done` must carry `revision` (422 without it) and is accepted only if that is the
current revision and the grant is bound to it (see `needs_ack`); other targets may carry it.

## Idempotent retries

Create, revise (reopen included), force, review, check and ack accept
`Idempotency-Key: <1-200 of A-Z a-z 0-9 . _ : ->`, scoped to the caller. The outcome of the first
request is stored in the same transaction as the change. A repeat with the same key and the same
body writes nothing and answers `Idempotent-Replayed: true` with:

- the **original outcome** as the body: the task exactly as the first request left it. Its lease
  fields (`live`, `seconds_left`) are computed as of `replay.recorded_at`, so they describe the
  grant as it was issued, not whether it is still valid;
- `replay: {recorded_at, original_outcome_available: true, current}`, where `current` is the task
  now and the only place that says whether a lease is live now.

A key recorded before outcomes were stored (an upgraded board) has no original outcome to return:
the body is only `{"replay": {"recorded_at", "original_outcome_available": false, "current"}}`,
without task fields. Reusing a key for a different request is a 422 `idempotency-key-reused`. The
Python SDK sends a fresh key per call and retries timeouts and dropped connections with the same
key. The CLI's `--idempotency-key` reconciles an earlier invocation; `revise` with a key needs
`--expected-revision`, `--title` and `--body` (or `--body-file`) so that a retry never rebuilds its
request from a task the first attempt may have changed, and the human-readable output says when a
result was replayed.

## Task representation

```json
{
  "id": 7, "status": "running", "title": "...", "body": "...", "revision": 2,
  "priority": 1, "labels": ["api"], "created_by": "planner",
  "created_at": "2025-03-03T08:00:00Z", "updated_at": "2025-03-03T08:12:00Z",
  "generation": 3, "generation_holder": "kestrel",
  "claimed_revision": 1, "claimed_sha256": "…", "needs_ack": true,
  "lease": {"owner": "kestrel", "expires_at": "2025-03-03T08:17:00Z", "live": true, "seconds_left": 300.0},
  "progress": 40,
  "acceptance": "review", "review_state": null, "review_method": null, "verified": false,
  "acceptance_state": "not_done", "completion_event_id": null, "completed_revision": null,
  "completed_sha256": null
}
```

`acceptance_state` is `not_done`, `unreviewed` (done, no requirement, no review), `pending` (done,
review required), `accepted` or `rejected`.

## Events

`GET /events/stream?after=<id>&task_id=<id>&max_events=<n>` returns `text/event-stream`:

```text
retry: 2000
id: 20930

id: 20931
event: fence_rejected
data: {"id": 20931, "task_id": 7, "ts": "...", "actor": "kestrel", "type": "fence_rejected", "data": {...}}
```

The first message announces the starting cursor. The stream starts after the larger of `after`
and a valid `Last-Event-ID` header; without either it starts at the newest event. A `: keep-alive`
comment is sent every 15 s. To stay consistent, load a view from an endpoint that returns a
`cursor` (`/api/board`, `/api/tasks/{id}`) and subscribe with `after=<cursor>`.

Event types and the main `data` fields:

| Type | Data |
|---|---|
| `created` | `revision`, `sha256`, `title`, `priority`, `labels`, `acceptance` |
| `revised` | `revision`, `previous_revision`, `sha256`, `title`; while leased also `holder`, `generation`, `holder_must_ack` |
| `claimed` | `generation`, `ttl_seconds`, `expires_at`, `from_status`, `forced`, `revision`, `sha256`; a forced claim of finished work also `displaced_completion {event_id, revision, review_state, review_method}` |
| `renewed` | `generation`, `ttl_seconds`, `expires_at`, `extended` |
| `acknowledged` | `generation` (new), `previous_generation`, `revision`, `sha256`, `previous_revision`, `expires_at`, `progress_retained` (the progress carried over, or null) |
| `progress` | `generation`, `percent`, `message` |
| `status` | `from`, `to`, `cause` (`claim`, `report`, `release`, `reopen`, `review_rejected`, `evidence_rejected`, `lease_expired`, `force_takeover`), `generation`, `revision` (current); reports also `presented_revision`, `claimed_revision`; `done` also `sha256`; `message` |
| `note` | `generation`, `text` |
| `artifact` | `generation`, `name`, `uri`, `sha256`, `revision` (of the grant it was written under) |
| `released` | `generation`, `reason` (`done`, `failed`, `released`, `reopened`) |
| `revoked` | `generation`, `holder`, `reason` (`reopen`, `review_rejected`, `evidence_rejected`), `progress_reset` |
| `reviewed` | `verdict`, `reason`, `method` (`review`, `trusted_check`, `evidence_check`, `manager_override`), `checker`, `completion_event_id`, `revision`, `sha256` (of the completed brief), `generation`, `done_by`, `attribution` (`recorded` or `legacy`); a trusted check also `check {name, command, exit_code, output_sha256, suite_sha256, artifact {event_id, name, sha256}}`, an override `override {required}`, an evidence check `evidence` (artifact event ids; an observation, not a verdict) |
| `lease_expired` | `holder`, `generation`, `expired_at`, `observed_by`, `policy` |
| `claim_rejected` | `reason`, `status`, `holder`, `holder_generation`, `expires_at` |
| `fence_rejected` | `op`, `reason`, `presented_generation`, `current_generation`, `holder`, `lease_live` (for `stale_revision` also `presented_revision`, `claimed_revision`, `current_revision`) |
| `force_takeover` | `evicted`, `evicted_generation`, `new_owner`, `generation`, `ttl_seconds`, `reason`, `expires_at`, `from_status`, `revision`, `sha256`; on finished work also `displaced_completion` |

## Limits

Request bodies are bounded (titles 200, bodies 50,000, messages 4,000 characters), pages hold at
most 500 items and numeric inputs must fit SQLite's signed 64-bit integers. There is **no rate
limiting**: an authenticated client can write as fast as the single SQLite writer accepts (see
[benchmarks.md](benchmarks.md)). Put a proxy with rate limits in front of a shared deployment.

## curl walk-through

```bash
B=http://localhost:8765
M="Authorization: Bearer demo-planner-token-not-secret"
W="Authorization: Bearer demo-owl-token-not-secret"
curl -s -H "$M" -H 'content-type: application/json' -H 'Idempotency-Key: try-1' \
     -d '{"title":"Try it","labels":["sim"]}' $B/api/tasks
curl -s -H "$W" -H 'content-type: application/json' -d '{"ttl_seconds":60}' $B/api/tasks/<id>/claim
curl -s -H "$W" -H 'content-type: application/json' \
     -d '{"type":"status","generation":0,"status":"done","revision":1}' $B/api/tasks/<id>/report   # 409
```
