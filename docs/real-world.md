# Real-world numbers (anonymized)

The design comes from an internal board that ran for **9 consecutive weeks**. Six coding agents
were dispatched **about 1,900 tasks**. Only an anonymized per-agent aggregate of that system was
retained, in [`data/real_world_aggregate.json`](../data/real_world_aggregate.json). Agents are
called A to F. There are no task texts, names or timestamps. The charts are generated from the JSON
by `python scripts/real_world_charts.py`, and a test checks they are up to date.

These are **historical observations of the original tool**, which had a simpler protocol than this
rewrite. They show which failures occur in practice. What this rewrite does about them is verified
separately, by its tests and by `dispatch simulate` (see the README).

> **1,908 versus 1,900.** The per-agent task counts and the weekly counts sum to 1,908, while the
> log has 1,900 `created` events. The aggregate cannot explain the 8-task gap; both numbers are
> shown as they are.

## What happened

![Tasks per agent by last status](img/real-world-final-status.svg)

- **1,908 tasks** were attributed to the six agents' lanes; **1,825 (95.6%)** ended in `done`.
  Only 8 ended `failed`, 1 `blocked` and 3 `running`. **71** never received a status-change event
  at all (`final_None`).
- One agent (A) carried half the load: 991 tasks, 52%.
- **52 tasks were reopened** after `done` (2.8% of done tasks). B (6.4%) and F (5.0%) had the most
  rework; C had none.

![Tasks created per week](img/real-world-weekly.svg)

Weekly volume ranged from 126 to 367 tasks, with a peak in week 3.

## The failure modes this project is built around

![Safety events per agent](img/real-world-safety.svg)

- **47 observed rejected writes** (`fence_reject`): an agent tried to write with a stale generation
  and the old tool rejected it. They came from only two agents, A (20) and F (27). F had 11.4 per
  100 tasks, A had 2.0. The aggregate does not record what each write contained, so it cannot say
  how many would have overwritten a newer owner's work had they been accepted. The controlled
  comparison in the README measures that for one scripted scenario.
- **14 lease expiries** (A 10, D 2, F 2): agents that stopped renewing (crash, pause, or a long
  tool call).
- **6 rejected claims**: two agents went for the same task at the same moment.
- **1 force takeover** by the manager.
- **74 entries into `blocked`**, 54 of them from A.

These counts are small next to 1,900 tasks: the failures are rare. Because every rejection was
logged, each one can at least be counted and inspected.

## How long things took

![Minutes from creation to done](img/real-world-time-to-done.svg)

| Agent | Tasks | Done | Timed | Median min | P90 min | Reopened |
|---|---|---|---|---|---|---|
| A | 991 | 950 | 813 | 7.8 | 116.9 | 25 |
| B | 169 | 157 | 116 | 20.7 | 196.2 | 10 |
| C | 236 | 233 | 164 | 1.3 | 4.5 | 0 |
| D | 121 | 116 | 78 | 28.8 | 1,620.0 | 1 |
| E | 155 | 149 | 119 | 103.3 | 6,720.3 | 5 |
| F | 236 | 220 | 133 | 13.1 | 377.5 | 11 |

The tails dominate. Every agent's P90 is 3 to 65 times its median. E's P90 is about 4.7 days. The
aggregate does not separate working time from waiting time, so it cannot say what the tail
consists of.

## Comparison with the synthetic history

The seeded demo (`dispatch seed --tasks 2000 --seed 42`, see the README) was tuned to have the same
*shape*, not the same numbers: high completion, small but non-zero fencing, concentrated in a
"flaky" profile, and long tails in time to done. It has more lease expiries and fenced writes than
production on purpose, so the demo and the Agents page have something to show. Its rankings come
from the generator's profile parameters (see [evals.md](evals.md)).

## Limitations (please read before quoting these numbers)

- **Time to done is wall clock** from task creation to the *last* transition into `done`. It
  includes queueing, blocked time, nights and weekends. It does not measure agent speed.
- **"Timed" is smaller than "done".** Only tasks with an observed transition into `done` are timed
  (`n_timed`). Some tasks reached `done` without such an event, for example through an older event
  type, so 60% to 86% of done tasks are timed depending on the agent. The aggregate does not record
  which ones are missing.
- **`final_None`** means the task never received a status-change event. Its real outcome is
  unknown. It may have been done informally, abandoned or created by mistake.
- **Lanes, not owners.** `tasks` counts tasks *first created in an agent's lane*. A task that moved
  between agents counts once, for its first lane. Per-agent rates are therefore approximate.
- **1,908 versus 1,900.** See the note at the top: the per-agent and weekly counts sum to 1,908, the
  log has 1,900 `created` events, and the aggregate cannot explain the gap.
- **The original log mixed event vocabularies.** It contains both `claim` (96) and `claimed`
  (271), plus `release`, `renew` and `snapshot` types from different versions of the tool. Only
  about 367 claims for about 1,900 tasks means that **most tasks were assigned by lane and never
  went through the lease protocol at all**. The fencing numbers above come from the minority that
  did.
- **Notes dominate the log** (15,308 of about 20,000 events): agents narrated progress as free-text
  notes rather than structured `progress` events (73). This rewrite has a typed `progress` event
  with a percentage for that reason.
- Six agents over nine weeks is one deployment, not a benchmark. Nothing here says one coding agent
  product is better than another, and the agents are deliberately not identified.
