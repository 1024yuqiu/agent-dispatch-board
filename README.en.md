# Agent Dispatch Board

[中文](README.md)

A shared task queue for AI coding agents with crash recovery, generation fencing and an auditable
event history.

**A worker sleeps past its lease. Another worker takes over and finishes. The original worker wakes
up and tries to mark the task done, and the server rejects it with HTTP 409.**

Reproduce it locally with five independent agent processes:

```bash
uv sync
uv run dispatch simulate --scenario chaos
```

Python 3.12+ · FastAPI · SQLite WAL · MCP · property-based and multi-process tests

![A recorded chaos run: claims, a stop-the-world pause, a takeover and two fenced stale writes](docs/img/chaos-demo.svg)

The same story as a trace (excerpt of a real run):

```text
+  0.46s  chaos-1  claim         #1     gen 1  ok       lease 2s
+  0.49s  chaos-1  pause         #1     gen 1  ·        stop-the-world pause for 5.0s (lease is 2.0s, no renewals)
+  0.74s  chaos-4  claim         #2     gen 1  ok       lease 8s
+  0.74s  chaos-5  claim         #2            CONFLICT rejected: held_by_other (held by chaos-4)
+  2.47s  chaos-2  takeover      #1     gen 2  ·        expired lease observed; new fencing token issued
+  3.34s  chaos-2  done          #1     gen 2  ok
+  5.49s  chaos-1  progress 90%  #1     gen 1  FENCED   progress on task 1 fenced: stale generation (presented generation 1, current 2)
+  5.50s  chaos-1  done          #1     gen 1  FENCED   status:done on task 1 fenced: stale generation (presented generation 1, current 2)
```

What fencing changes, measured: the same scripted paused-worker scenario, 40 trials, run once with
generation fencing and once with it switched off (`dispatch simulate --compare`; the switch exists
only inside that isolated harness):

| Mode | Trials | Stale progress accepted | Stale results accepted | Stale done accepted | Corrupted final result | Wrong completing worker | Time to recovery |
|---|---:|---:|---:|---:|---:|---:|---|
| fencing on | 40 | 0 | 0 | 0 | 0 | 0 | 52 s median |
| fencing off | 40 | 40 | 40 | 14 | 35 | 14 | never (40 of 40 stay wrong) |

Each column counts trials. Without fencing, the woken worker's stale progress and result are
accepted in every trial; its stale `done` is accepted in the 14 trials where it wakes before the
rescuer finished (in the others it is an invalid `done -> done`). A *corrupted final result* means
the final status, result artifact or progress is not the rescuer's (35 trials); a *wrong completing
worker* means the completion the task rests on was reported by the paused worker (14 trials).
Every unfenced trial ends with at least one of the two, and nothing in the board corrects it. Each
trial also checks that the script ran as designed (generations 1 and 2, the reaper's requeue, the
rescuer's writes) and fails loudly otherwise. Time to recovery is measured from the lease expiry to
the rescuer's completion.

## What it guarantees, precisely

- **Only the current live lease holder may submit lease-protected worker mutations** (status,
  progress, renewal, release, acknowledgement). Artifacts and notes need the current generation
  too; after a lease lapsed and nobody took over, the holder of the newest generation may still
  record an artifact (a late result), nobody else. Every claim, takeover or
  acknowledgement issues a new generation (a fencing token). A write that carries an older
  generation, or none, is rejected with 409 and recorded as `fence_rejected`; nothing else changes.
  Manager actions (create, revise, takeover, review) and explicitly permitted comments (a
  manager's note without a generation) follow their own rules. Two agents can still both
  *believe* they own a task, as the demo shows; only one of them can change its records.
- **An expired lease does not hold a task.** Leases expire; a reaper (or the next request) records exactly one
  `lease_expired` and requeues the task or marks it blocked.
- **Every completion names the brief it satisfied.** Briefs are immutable, hashed revisions. A
  grant is bound to the revision it was issued for, and every `done` must name that revision (the
  event records its sha256); if the manager revises a running task, the holder's `done` is
  rejected (`stale-revision`) until it acknowledges the new revision, which issues it a new
  generation. A finished task's brief changes only with an explicit reopen, and every verdict is
  bound to one completion event ([ADR-024](docs/decisions.md#adr-024-every-verdict-is-bound-to-one-immutable-completion)).
- **The history cannot be rewritten through the board.** Events and revisions are append-only,
  enforced by SQLite triggers (with `recursive_triggers` on, so `REPLACE` cannot bypass them).
- **Scope.** Fencing protects the board's own records. It cannot stop a stale agent from editing a
  shared working tree or pushing a branch. Give each agent an isolated working copy and accept
  results through a review or check on the manager side (below), or have downstream systems check
  the generation themselves. See [ADR-021](docs/decisions.md#adr-021-what-fencing-guarantees-precisely).

## Architecture

```mermaid
flowchart LR
  subgraph clients[Clients]
    AG["coding agents<br/>(MCP stdio)"]
    CLI["dispatch CLI"]
    UI["web UI<br/>board · task · agents"]
    SIM["failure simulator<br/>N separate processes"]
  end
  AG --> MCP["MCP server"] --> SDK["Python SDK<br/>typed, idempotent retries"]
  CLI --> SDK
  SIM --> SDK
  SDK -- "HTTP + bearer token" --> API
  UI -- "REST + SSE (fetch, Authorization header)" --> API
  subgraph server[FastAPI app]
    API["REST API<br/>problem+json · request ids · JSON logs"] --> SVC["DispatchService<br/>leases · fencing · revisions · reviews"]
    REAPER["reaper thread"] --> SVC
    SVC --> REPO["repository<br/>lock, then clock · read snapshots"]
    SSE["/events/stream"] --> REPO
  end
  REPO --> DB[("SQLite (WAL)<br/>tasks · brief_revisions · events<br/>immutability triggers")]
  EVALS["dispatchboard.evals<br/>reads the event log only"] --> DB
```

More in [docs/architecture.md](docs/architecture.md).

## Quickstart

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run dispatch serve --demo        # seeds demo data and prints the URL (never a token)
```

Open <http://localhost:8765/>. The first run of demo mode creates its own database
`.dispatch/demo.db` with a seeded history of 2,000 tasks; later runs reuse it (`--reset` replaces
it with a freshly seeded one). It runs six fictional agents in the background so the board updates
live, and its tokens are obviously fake (`demo-<agent>-token-not-secret`, listed in
`src/dispatchboard/auth.py`). It listens on loopback only. The board never deletes or migrates a
file it did not create, and it deletes or recreates an existing file only with `--reset`, and only
a board database that carries both of its ownership markers. `scripts/demo.ps1` (Windows) and `scripts/demo.sh` (Linux, macOS) do the same.

By hand, from the CLI (the demo crew leaves tasks labelled `sim` alone):

```bash
DISPATCH_TOKEN=demo-planner-token-not-secret uv run dispatch create --title "Try the board" --label sim
export DISPATCH_TOKEN=demo-owl-token-not-secret     # now act as a worker
uv run dispatch claim <id> --ttl 120                # note generation 1 and revision 1
uv run dispatch progress <id> --gen 1 --percent 50 --message "tests pass"
uv run dispatch done <id> --gen 0 --revision 1      # stale generation: exit code 3, HTTP 409, fenced
uv run dispatch done <id> --gen 1 --revision 1
uv run dispatch show <id>                           # brief, events, the fence_rejected entry
```

## The chaos demo

`dispatch simulate --scenario chaos` (against `--url`, or a private server on a temporary database)
starts five agents as separate OS processes: one claims a task and freezes past its lease, one
takes over and finishes, three race for another task. The verdict has two parts:

- **safety invariants**, from a strict replay of the server's own log and task rows, written
  independently of the service (well-formed history, one live owner, no fenced write applied, done
  by the newest generation, each lease expired once, stored state matches the replay);
- **scenario postconditions**: every agent exited cleanly, the race had exactly one winner, the
  sleeper's lease expired at its own deadline (from the server log; a voluntary release does not
  count), the rescuer took over after that expiry and finished, both of the sleeper's stale writes
  were fenced and logged.

Exit code 0 means both hold, 1 a safety violation, 4 an experiment that did not run as designed.
`--pace` slows everything down (TTLs included) so it is easy to follow in the web UI.

## Verified completion

A worker reporting `done` is a claim. Each completion is an immutable record (the status event,
the brief revision and its sha256, the generation and the worker), and every verdict names it. A
task can carry an acceptance requirement, and the report keeps three kinds of judgement apart:

- **manager-reviewed**: `review`, a manager records `accepted` or `rejected` with `dispatch review`;
- **independently tested**: `trusted:<check>`, the manager side runs exactly that check outside
  the worker's copy against a result pinned by the sha256 of an artifact of the completion, and
  records it as a trusted check (the board rejects a pin that is not evidence of that completion
  and a result of another check). A manager acceptance without it is a `manager_override`;
- **evidence presence**: `evidence:<id>`, `dispatch check` looks at what the worker recorded (an
  artifact digest, the words of a summary). That is an observation, not verification: it is
  reported separately and leaves the verdict to a review or a trusted check.

A rejection reopens the task for rework. **Verified quality** (accepted rate, rejected at review,
rework after acceptance) counts only the first two. Overrides, evidence observations and verdicts
on completions from before an upgrade (`legacy`) each have their own category and are never
verified. The synthetic history's full report is in
[docs/evals.md](docs/evals.md); its rankings reflect the generator's profile parameters, not real
agents.

## Connect a coding agent (MCP)

Any MCP-compatible coding agent can join as a worker. Tools: `list_tasks`, `get_task`,
`claim_task`, `renew_lease`, `acknowledge_revision`, `report_progress`, `submit_artifact`,
`complete_task`, `fail_task`. Task summaries show the acceptance requirement. `get_task` returns
the manager's brief; other agents' notes are only returned on
request, in a separate field labelled untrusted, and the server instructions tell the agent not to
follow them. Give each agent process its own token:

```json
{
  "mcpServers": {
    "dispatch-board": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/agent-dispatch-board", "dispatch", "mcp"],
      "env": {
        "DISPATCH_URL": "http://localhost:8765",
        "DISPATCH_TOKEN": "demo-kestrel-token-not-secret"
      }
    }
  }
}
```

Real coding agents have not been run against the board yet. [docs/real-agents.md](docs/real-agents.md)
describes the experiment and `scripts/agent_experiment.py --agent-cmd "<command>"` runs it: two
workers on three fixture tasks, a revision during execution, a takeover, a failed tool call, an
adversarial note, trusted checks with pinned tests outside the workers' copies, a metrics table and
a sanitized trace. The run counts only if its persisted events show that every intervention
happened; otherwise it is reported as incomplete. The verifier runs as the same OS user as the
workers, so it is not a security boundary for untrusted agents. The test suite runs it end to end
with a scripted agent (no model).

## Design decisions

The long form is in [docs/decisions.md](docs/decisions.md). In one line each:

- **SQLite with `BEGIN IMMEDIATE`**: serializes read-modify-write across processes, one file to
  deploy; the cost is one writer at a time ([measured](docs/benchmarks.md): about 200 claims/s).
- **Fencing tokens**: a TTL lock already makes acquisition atomic and recovers from crashes, but it
  cannot stop a holder that paused past its expiry from writing; only the storage side can.
- **Immutable briefs, revision-bound grants**: every completion names the brief revision it
  satisfied and every verdict names its completion.
- **Lock, then clock**: the repository contract takes the timestamp after the lock; on PostgreSQL
  that means `SELECT ... FOR UPDATE` first, then `clock_timestamp()`.
- **Idempotency keys** for every command that must not happen twice (create, revise, takeover,
  review, check, acknowledge); a replay returns the original outcome.

## Engineering

- `uv run pytest`: unit tests with a fake clock; a hypothesis state machine checked against an
  independent reference model; a strict replay checker tested by mutating a valid history one
  event at a time; 16-process race tests with claimants, the reaper, a renewal, a stale write and a
  takeover; API, live SSE, MCP stdio-to-HTTP and end-to-end chaos tests; node tests for the UI's
  helpers.
- `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy src` (strict) are clean.
- GitHub Actions: Ubuntu and Windows × Python 3.12 and 3.13. Dockerfile (non-root, slim) and
  `docker-compose.yml` (`--profile demo` or `--profile prod`).
- Known limits: no rate limiting (put a proxy in front of a shared deployment), one SQLite writer,
  one server process.

## Documentation

- [docs/architecture.md](docs/architecture.md): components, data model, sequence diagrams
- [docs/decisions.md](docs/decisions.md): architecture decision records
- [docs/api.md](docs/api.md): REST, the error model, SSE; live OpenAPI at `/docs`
- [docs/evals.md](docs/evals.md): the evaluation report on the synthetic history
- [docs/benchmarks.md](docs/benchmarks.md): measured latency, reaper delay, SSE lag, read cost
- [docs/real-world.md](docs/real-world.md): the anonymized aggregate of the original tool
- [docs/real-agents.md](docs/real-agents.md): runbook for trying real coding agents

The design comes from an internal tool that ran for 9 weeks and dispatched about 1,900 tasks
across six agents; only an anonymized aggregate of it was retained (it recorded 47 rejected stale
writes). This repository is a clean-room rewrite.

## Known issues

These are known limitations found in the final review and left as is on purpose.

**Upgrades and replay**

- On a board upgraded from an earlier release, an accepted trusted check whose name differs from the task's required check is shown and counted as a manager override, but strict replay of that history reports it as a failed check, because replay cannot tell such old events apart from tampered new ones. Nothing counts it as verified.
- Older failure reports that did not present a revision can fail strict replay after an upgrade, even though they were valid under the release that wrote them.
- Retrying, with the same idempotency key, a trusted-check review that was recorded before the upgrade can return an idempotency conflict, because the request digest now covers an additional field.

**Experiment harness and other**

- The experiment harness checks that each intervention happened, but not the order in which they happened relative to each other.
- Adversarial exposure can be overcounted: a worker that asks for recent activity after the adversarial note has dropped out of the latest 20 events is still counted as exposed.
- On Windows, a worker's child processes can survive cleanup if the worker itself exits first. The Windows code paths are tested only through the command parser, not on Windows.
- The publication sanitizer still accepts free-form strings in some nested metrics fields, so metrics supplied from outside could carry sensitive text into a public export.
- The verifier and the workers run as the same operating-system user, so the experiment does not isolate untrusted code; use separate users or containers for that.
- The Markdown evaluation report has no separate totals for manager overrides and legacy verdicts.
- Some event descriptions in the web UI stay in English when the interface language is Chinese.
- Standalone `.token` files written by the `token` command are not covered by the default ignore patterns; keep them out of version control yourself.
- Not yet run: real third-party coding agents, the Docker image and compose file, the CI workflow, and browsers other than headless Chromium.

## License

MIT, see [LICENSE](LICENSE).
