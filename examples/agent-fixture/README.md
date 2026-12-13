# Agent fixture: three small, independently verifiable tasks

A tiny repository for trying the board with real coding agents (see
[docs/real-agents.md](../../docs/real-agents.md)). Each task changes one file and has its own
check in `checks/`. In the starting state all three checks fail; a correct solution makes exactly
its own check pass.

| Task | File to change | Check |
|---|---|---|
| 1. Implement `slugify` | `fixture/slug.py` | `python -m unittest checks.test_slug` |
| 2. Fix `parse_duration` | `fixture/duration.py` | `python -m unittest checks.test_duration` |
| 3. Add `--json` to the word counter | `fixture/wc.py` | `python -m unittest checks.test_wc` |

The checks are **trusted** only when the manager side runs them from its own pinned copy against
the result a worker pinned (the sha256 of the changed file, recorded as an artifact of the
completion), never inside the worker's copy. `scripts/agent_experiment.py` does exactly that, and
workers get the fixture without `checks/`.

`scripted_agent.py` is a stand-in agent without a model that uses the MCP tools as instructed; the
test suite runs the whole experiment with it.
