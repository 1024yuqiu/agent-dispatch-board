# Evaluation report on the synthetic history

`dispatch eval` computes per-agent metrics from the event log alone. The numbers below are for the
synthetic history produced by

```bash
uv run dispatch seed --tasks 2000 --seed 42 --db .dispatch/seed42.db
uv run dispatch eval --db .dispatch/seed42.db --format md
```

2,000 tasks and 24,381 events over 67.9 simulated days. Final status: 1,956 done, 44 failed.

**Read this first.** The six agents are fictional profiles in
[`src/dispatchboard/seed.py`](../src/dispatchboard/seed.py). Each profile has fixed parameters:
median task duration, failure, block and pause probabilities, how often it grabs other agents' work,
and how sloppy it is (the probability that the manager rejects its `done` at review). The rankings
below therefore show the generator's parameters coming back out of the event log. They say nothing
about any real coding agent. Their purpose is to show that the metrics recover known differences
from the log, and what the two report sections look like.

## Operational metrics (as reported by the workers)

A worker's own `done` counts here; nobody has checked the work yet.

| Agent | Profile | Claimed | Completed | Completion | First pass | Rework | Blocked | Median min to done | P90 min to done | Claim conflicts | Fenced writes | Lease expiries |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| kestrel | fast but sloppy | 514 | 376 | 73.2% | 70.4% | 23.6% | 3.5% | 14.3 | 538.6 | 44 | 9 | 9 |
| magpie | grabs other agents' work | 455 | 383 | 84.2% | 82.0% | 11.0% | 2.6% | 20.1 | 562.6 | 130 | 13 | 13 |
| metronome | steady | 425 | 384 | 90.3% | 89.4% | 6.6% | 1.9% | 35.8 | 464.1 | 2 | 1 | 1 |
| owl | asks questions (often blocked) | 377 | 274 | 72.7% | 71.9% | 7.8% | 22.6% | 62.1 | 604.5 | 6 | 6 | 2 |
| gremlin | flaky, long pauses | 373 | 256 | 68.6% | 67.8% | 9.3% | 3.2% | 34.2 | 428.0 | 8 | 64 | 63 |
| tortoise | slow but careful | 333 | 283 | 85.0% | 84.4% | 7.3% | 4.8% | 93.7 | 514.0 | 4 | 9 | 4 |

## Verified quality (manager reviews; no trusted checks in the synthetic history)

Every seeded task carries `acceptance: review`, and the simulated manager reviews every reported
`done`. "Done" counts distinct tasks the agent moved into `done`; "Reviewed" counts review
verdicts, which can be more than one per task when a rejected task comes back.

| Agent | Done | Reviewed | Accepted | Rejected at review | Accepted rate | Rejected rate | Rework after acceptance |
|---|---|---|---|---|---|---|---|
| kestrel | 474 | 492 | 390 | 102 | 79.3% | 20.7% | 3.6% |
| magpie | 419 | 430 | 391 | 39 | 90.9% | 9.1% | 2.1% |
| metronome | 407 | 410 | 394 | 16 | 96.1% | 3.9% | 2.8% |
| owl | 294 | 297 | 285 | 12 | 96.0% | 4.0% | 3.9% |
| gremlin | 279 | 281 | 262 | 19 | 93.2% | 6.8% | 2.7% |
| tortoise | 303 | 304 | 294 | 10 | 96.7% | 3.3% | 4.1% |

The two sections disagree on purpose: kestrel finishes fast and often, and is the agent most
often rejected at review.

## Event totals

| Event | Count | Event | Count |
|---|---|---|---|
| created | 2,000 | renewed | 5,123 |
| claimed | 2,552 | progress | 2,483 |
| claim_rejected | 194 | artifact | 667 |
| force_takeover | 10 | status | 5,564 |
| lease_expired | 92 | released | 2,460 |
| fence_rejected | 102 | reviewed | 2,214 |
| revised | 460 | revoked | 460 |

## Definitions

The metric definitions are at the top of
[`src/dispatchboard/evals/metrics.py`](../src/dispatchboard/evals/metrics.py). In short: time to
done is wall clock from creation (including queue and blocked time); completion, first-pass and
blocked rates use the agent's claimed tasks as denominator; rework uses its done tasks; accepted
and rejected rates use the reviews of its dones. The UI's Agents page shows the same two sections.
