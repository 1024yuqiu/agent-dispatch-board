"""The chaos scenario: end to end with real processes, and its verdict logic (H7, M7)."""

from __future__ import annotations

import io
import os
import socket
from typing import Any

import pytest

from dispatchboard.api.schemas import EventOut
from dispatchboard.auth import DEMO_MANAGER
from dispatchboard.clock import FakeClock
from dispatchboard.errors import DomainError
from dispatchboard.models import Actor, Role, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.chaos import (
    ChaosConfig,
    ChaosResult,
    private_server,
    run_chaos,
    scenario_postconditions,
)
from dispatchboard.sim.invariants import Check, all_ok, check_invariants
from dispatchboard.storage.sqlite import SqliteRepository

PORT = int(os.environ.get("DISPATCH_TEST_PORT", "18765"))
NAMES = ("chaos-1", "chaos-2", "chaos-3", "chaos-4", "chaos-5")


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _steps(result: ChaosResult, agent: str, op: str, task: int) -> list[dict[str, Any]]:
    return [
        r for r in result.timeline if r["agent"] == agent and r["op"] == op and r["task"] == task
    ]


@pytest.mark.slow
@pytest.mark.skipif(not _port_free(PORT), reason=f"port {PORT} is busy")
def test_chaos_scenario_fences_the_stale_writer() -> None:
    url = f"http://127.0.0.1:{PORT}"
    out = io.StringIO()
    with private_server(url, out=io.StringIO()) as live:
        result = run_chaos(ChaosConfig(url=live, agents=5, tasks=6, ttl=1.5, pause=3.5), out=out)
    text = out.getvalue()
    assert result.outcome == "ok", text
    assert all(c.ok for c in result.checks)
    assert {c.name for c in result.postconditions} == {
        "agents_exited_cleanly",
        "no_agent_errors",
        "race_has_one_winner",
        "sleeper_lease_expired",
        "rescuer_took_over_and_finished",
        "sleeper_stale_writes_fenced",
        "expected_final_states",
    }
    sleeper_task, race_task = result.task_ids[0], result.task_ids[1]

    # the sleeper: claimed generation 1, then both stale writes were fenced
    [claim] = _steps(result, "chaos-1", "claim", sleeper_task)
    assert (claim["outcome"], claim["generation"]) == ("ok", 1)
    progress = _steps(result, "chaos-1", "progress", sleeper_task)
    assert [(p["outcome"], p["generation"]) for p in progress] == [("ok", 1), ("fenced", 1)]
    assert progress[1]["reason"] == "stale_generation"
    [done] = _steps(result, "chaos-1", "status:done", sleeper_task)
    assert (done["outcome"], done["generation"], done["reason"]) == (
        "fenced",
        1,
        "stale_generation",
    )

    # the rescuer: took over as generation 2 and finished
    [takeover] = _steps(result, "chaos-2", "claim", sleeper_task)
    assert (takeover["outcome"], takeover["generation"]) == ("ok", 2)
    [finished] = _steps(result, "chaos-2", "status:done", sleeper_task)
    assert (finished["outcome"], finished["generation"]) == ("ok", 2)

    # the race: exactly one winner, everyone else rejected because it was held
    first = {a: _steps(result, a, "claim", race_task)[0] for a in NAMES[2:]}
    assert sorted(r["outcome"] for r in first.values()) == ["conflict", "conflict", "ok"]
    assert {r["reason"] for r in first.values() if r["outcome"] == "conflict"} == {"held_by_other"}
    assert "all invariants hold" in text
    assert "FENCED" in text


def test_private_server_refuses_remote_hosts() -> None:
    with (
        pytest.raises(RuntimeError, match="non-loopback"),
        private_server("http://board.example.invalid:80"),
    ):
        pass  # pragma: no cover


def test_pace_scales_ttl_and_pause_and_is_validated() -> None:
    cfg = ChaosConfig(url="http://127.0.0.1:9", ttl=2, pause=5, pace=3)
    assert (cfg.lease_seconds, cfg.pause_seconds) == (6, 15)
    cfg.validate(min_ttl=1, max_ttl=3600)
    with pytest.raises(ValueError, match="below the server minimum"):
        ChaosConfig(url="x", ttl=2, pause=5, pace=0.25).validate(min_ttl=1, max_ttl=3600)
    with pytest.raises(ValueError, match="above the server maximum"):
        ChaosConfig(url="x", ttl=100, pause=500).validate(min_ttl=1, max_ttl=300)
    with pytest.raises(ValueError, match="must outlast"):
        ChaosConfig(url="x", ttl=2, pause=2.2).validate(min_ttl=1, max_ttl=3600)
    with pytest.raises(ValueError, match="at least 4 agents"):
        ChaosConfig(url="x", agents=3).validate(min_ttl=1, max_ttl=3600)


def _server_history(*, expire: bool) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """The scenario driven through the real service: the sleeper's lease either expires (the
    designed run) or is released voluntarily (the reviewer's look-alike)."""
    clock = FakeClock()
    repo = SqliteRepository(":memory:")
    try:
        svc = DispatchService(repo, clock, default_ttl=8, min_ttl=1, max_ttl=3600)
        manager = Actor(DEMO_MANAGER, Role.MANAGER)
        sleeper, rescuer, *racers = (Actor(n, Role.WORKER) for n in NAMES)
        t1 = svc.create_task(manager, "sleeper task", "b").id
        t2 = svc.create_task(manager, "race task", "b").id
        gen = svc.claim(sleeper, t1, ttl_seconds=2).generation
        svc.report_progress(sleeper, t1, gen, percent=30)
        svc.claim(racers[0], t2)
        for other in racers[1:]:
            with pytest.raises(DomainError):
                svc.claim(other, t2)
        if expire:
            clock.advance(3)
            svc.reap_expired()
        else:
            svc.release(sleeper, t1, gen)
        rescue = svc.claim(rescuer, t1).generation
        svc.report_status(rescuer, t1, rescue, TaskStatus.DONE, revision=1)
        svc.report_status(racers[0], t2, 1, TaskStatus.DONE, revision=1)
        for stale in (
            lambda: svc.report_progress(sleeper, t1, gen, percent=90),
            lambda: svc.report_status(sleeper, t1, gen, TaskStatus.DONE, revision=1),
        ):
            with pytest.raises(DomainError):
                stale()
        events = [EventOut.build(e).model_dump(mode="json") for e in repo.iter_events()]
        final = {
            tid: {
                "status": svc.get_task(tid).status.value,
                "generation": svc.get_task(tid).generation,
                "generation_holder": svc.get_task(tid).generation_holder,
            }
            for tid in (t1, t2)
        }
        return events, final
    finally:
        repo.close()


def _good_run(*, expire: bool = True) -> dict[str, Any]:
    def rec(
        agent: str,
        op: str,
        task: int,
        outcome: str = "ok",
        gen: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "agent": agent,
            "action": op,
            "op": op,
            "task": task,
            "outcome": outcome,
            "generation": gen,
            "reason": reason,
            "detail": "",
        }

    timeline = [
        rec("chaos-1", "claim", 1, gen=1),
        rec("chaos-3", "claim", 2, gen=1),
        rec("chaos-4", "claim", 2, "conflict", reason="held_by_other"),
        rec("chaos-5", "claim", 2, "conflict", reason="held_by_other"),
        rec("chaos-2", "claim", 1, gen=2),
        rec("chaos-2", "status:done", 1, gen=2),
        rec("chaos-1", "progress", 1, "fenced", 1, "stale_generation"),
        rec("chaos-1", "status:done", 1, "fenced", 1, "stale_generation"),
    ]
    events, final = _server_history(expire=expire)
    return {
        "timeline": timeline,
        "exits": dict.fromkeys(NAMES, 0),
        "names": NAMES,
        "sleeper_task": 1,
        "race_task": 2,
        "events": events,
        "final": final,
    }


def _failed(run: dict[str, Any]) -> set[str]:
    return {c.name for c in scenario_postconditions(**run) if not c.ok}


def test_postconditions_accept_the_designed_run() -> None:
    assert _failed(_good_run()) == set()


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        (lambda r: r["exits"].update({"chaos-2": 1}), "agents_exited_cleanly"),
        (lambda r: r["exits"].pop("chaos-4"), "agents_exited_cleanly"),
        (
            lambda r: r["timeline"].append(
                {
                    "agent": "chaos-2",
                    "action": "error",
                    "op": "error",
                    "task": None,
                    "outcome": "error",
                    "generation": None,
                    "reason": None,
                    "detail": "boom",
                }
            ),
            "no_agent_errors",
        ),
        (lambda r: r["timeline"][2].update(outcome="ok", generation=1), "race_has_one_winner"),
        (lambda r: r["timeline"][5].update(outcome="conflict"), "rescuer_took_over_and_finished"),
        (lambda r: r["timeline"][6].update(outcome="ok"), "sleeper_stale_writes_fenced"),
        (lambda r: r["timeline"][7].update(agent="chaos-4"), "sleeper_stale_writes_fenced"),
        (lambda r: r["events"].pop(), "sleeper_stale_writes_fenced"),
        (
            lambda r: r["events"].remove(
                next(e for e in r["events"] if e["type"] == "lease_expired")
            ),
            "sleeper_lease_expired",
        ),
        (
            lambda r: next(e for e in r["events"] if e["type"] == "lease_expired")["data"].update(
                expired_at="2000-01-01T00:00:00.000000Z"
            ),
            "sleeper_lease_expired",
        ),
        (
            lambda r: next(e for e in r["events"] if e["type"] == "lease_expired").update(
                ts="2000-01-01T00:00:00.000000Z"
            ),
            "sleeper_lease_expired",
        ),
        (
            lambda r: next(e for e in r["events"] if e["data"].get("cause") == "lease_expired")[
                "data"
            ].update(to="failed"),
            "sleeper_lease_expired",
        ),
        (
            lambda r: r["events"].remove(
                next(
                    e
                    for e in r["events"]
                    if e["type"] == "status"
                    and e["actor"] == "chaos-2"
                    and e["data"]["to"] == "done"
                )
            ),
            "rescuer_took_over_and_finished",
        ),
        (lambda r: r["final"][2].update(status="running"), "expected_final_states"),
    ],
)
def test_postconditions_catch_an_incomplete_experiment(damage: Any, expected: str) -> None:
    run = _good_run()
    damage(run)
    assert expected in _failed(run)


def test_outcomes_separate_safety_from_incomplete_experiments() -> None:
    ok, bad = Check("x", True, ""), Check("x", False, "")
    assert ChaosResult([ok], [ok], [], {}, []).outcome == "ok"
    assert ChaosResult([bad], [ok], [], {}, []).outcome == "safety_violation"
    assert ChaosResult([bad], [bad], [], {}, []).outcome == "safety_violation"
    assert ChaosResult([ok], [bad], [], {}, []).outcome == "incomplete"


def test_a_voluntary_release_is_not_the_designed_expiry() -> None:
    """The reviewer's history: the sleeper releases at once, no time passes, nothing expires;
    the rescuer claims and finishes and both stale writes are fenced. Replay accepts it (it is a
    valid history), the postconditions must not."""
    run = _good_run(expire=False)
    assert all_ok(check_invariants(run["events"], managers=[DEMO_MANAGER]))
    assert _failed(run) == {"sleeper_lease_expired", "rescuer_took_over_and_finished"}
    detail = next(
        c.detail for c in scenario_postconditions(**run) if c.name == "sleeper_lease_expired"
    )
    assert "released its lease itself" in detail
