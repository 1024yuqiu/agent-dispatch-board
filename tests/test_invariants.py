"""The strict replay checker: one canonical valid history, then one mutation at a time.

The canonical history is produced by the real service, so it is exactly what the board writes.
Every mutation (a changed field, a missing or extra event, a wrong actor) must be caught.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from dispatchboard.api.schemas import EventOut
from dispatchboard.clock import FakeClock, from_iso, to_iso
from dispatchboard.errors import DomainError
from dispatchboard.models import Actor, Role, Task, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import CHECK_NAMES, all_ok, check_invariants, snapshot_of
from dispatchboard.storage.sqlite import SqliteRepository

MANAGER = Actor("planner", Role.MANAGER)
A = Actor("a", Role.WORKER)
B = Actor("b", Role.WORKER)
SHA = "c" * 64

Events = list[dict[str, Any]]


def _canonical() -> tuple[Events, dict[int, Task], list[dict[str, Any]]]:
    clock = FakeClock()
    repo = SqliteRepository(":memory:")
    svc = DispatchService(repo, clock, default_ttl=60, max_ttl=3600)
    rejections: list[dict[str, Any]] = []

    def rejected(agent: Actor, task_id: int, gen: int | None, fn: Callable[[], object]) -> None:
        with pytest.raises(DomainError):
            fn()
        rejections.append({"task_id": task_id, "agent": agent.name, "presented_generation": gen})

    def tick(seconds: float = 1) -> None:
        clock.advance(seconds)

    try:
        # task 1: revision during work + ack, expiry, takeover, fenced write, review rejected,
        # rework, accepted
        t1 = svc.create_task(MANAGER, "alpha", "v1", acceptance="review").id
        tick()
        g1 = svc.claim(A, t1, ttl_seconds=10).generation
        tick()
        svc.report_progress(A, t1, g1, percent=30, message="started")
        tick()
        svc.revise_task(MANAGER, t1, "alpha", "v2", expected_revision=1)
        tick()
        g1 = svc.acknowledge(A, t1, g1, 2).generation  # a new generation for revision 2
        svc.renew(A, t1, g1, ttl_seconds=10)
        svc.add_note(A, t1, g1, "working on v2")
        svc.add_note(MANAGER, t1, None, "manager comment")
        tick(11)
        g2 = svc.claim(B, t1, ttl_seconds=60).generation
        tick()
        rejected(A, t1, g1, lambda: svc.report_progress(A, t1, g1, percent=90))
        svc.add_artifact(B, t1, g2, name="result", uri="artifact://b", sha256=SHA)
        tick()
        svc.report_status(B, t1, g2, TaskStatus.DONE, message="done", revision=2)
        tick()
        svc.review(
            MANAGER,
            t1,
            "rejected",
            reason="missing tests",
            expected_completion=svc.get_task(t1).completion_event_id,
        )
        tick()
        g3 = svc.claim(A, t1).generation
        tick()
        svc.report_status(A, t1, g3, TaskStatus.DONE, message="with tests", revision=2)
        svc.review(
            MANAGER,
            t1,
            "accepted",
            reason="ok",
            expected_completion=svc.get_task(t1).completion_event_id,
        )

        # task 2: block and release, claim from blocked, takeover, fail, reopen, claim race
        t2 = svc.create_task(MANAGER, "beta", "b").id
        tick()
        g = svc.claim(A, t2).generation
        svc.report_status(A, t2, g, TaskStatus.BLOCKED, message="question")
        svc.release(A, t2, g, reason="waiting")
        tick()
        svc.claim(B, t2)
        tick()
        g = svc.force_takeover(MANAGER, t2, reason="rebalance", new_owner=A.name).generation
        svc.report_status(A, t2, g, TaskStatus.FAILED, message="no access", revision=1)
        tick()
        svc.revise_task(
            MANAGER,
            t2,
            "beta",
            "b, with access",
            expected_revision=1,
            reopen=True,
            expected_completion=svc.get_task(t2).completion_event_id,
        )
        tick()
        svc.claim(B, t2)
        with pytest.raises(DomainError):
            svc.claim(A, t2)  # claim rejected: not a fenced write

        # task 3: reaper expiry, reopen of a requeued task, a release
        t3 = svc.create_task(MANAGER, "gamma", "c").id
        svc.claim(A, t3, ttl_seconds=5)
        tick(6)
        svc.reap_expired()
        tick()
        svc.revise_task(
            MANAGER,
            t3,
            "gamma",
            "c",
            expected_revision=1,
            reopen=True,
            expected_generation=svc.get_task(t3).generation,
        )
        tick()
        g = svc.claim(B, t3).generation
        svc.release(B, t3, g)

        events = [EventOut.build(e).model_dump(mode="json") for e in repo.iter_events()]
        tasks, _ = svc.list_tasks()
        return events, {t.id: t for t in tasks}, rejections
    finally:
        repo.close()


CANONICAL, SNAPSHOTS, REJECTIONS = _canonical()


def run(events: Events, snapshots: dict[int, Any] | None = None, **kwargs: Any) -> dict[str, bool]:
    checks = check_invariants(
        events,
        managers=[MANAGER.name],
        client_rejections=kwargs.pop("client_rejections", REJECTIONS),
        snapshots=SNAPSHOTS if snapshots is None else snapshots,
    )
    return {c.name: c.ok for c in checks}


def test_the_canonical_history_is_valid() -> None:
    result = run(CANONICAL)
    assert result == dict.fromkeys(CHECK_NAMES, True)
    types = {e["type"] for e in CANONICAL}
    assert {"acknowledged", "revoked", "reviewed", "force_takeover", "lease_expired"} <= types


def _find(events: Events, task: int, kind: str, n: int = 0, **data: Any) -> int:
    hits = [
        i
        for i, e in enumerate(events)
        if e["task_id"] == task
        and e["type"] == kind
        and all(e["data"].get(k) == v for k, v in data.items())
    ]
    return hits[n]


def _edit(kind: str, task: int, n: int = 0, *, where: dict[str, Any] | None = None, **change: Any):
    def mutate(events: Events) -> Events:
        i = _find(events, task, kind, n, **(where or {}))
        for key, value in change.items():
            if key == "actor":
                events[i]["actor"] = value
            elif key == "ts":
                events[i]["ts"] = value(events[i]["ts"])
            elif key == "type":
                events[i]["type"] = value
            elif value is _DROP:
                events[i]["data"].pop(key)
            else:
                events[i]["data"][key] = value
        return events

    return mutate


def _drop(kind: str, task: int, n: int = 0, **where: Any):
    def mutate(events: Events) -> Events:
        del events[_find(events, task, kind, n, **where)]
        return events

    return mutate


def _duplicate(kind: str, task: int, n: int = 0, **where: Any):
    def mutate(events: Events) -> Events:
        i = _find(events, task, kind, n, **where)
        extra = copy.deepcopy(events[i])
        extra["id"] = max(e["id"] for e in events) + 1
        events.append(extra)
        return events

    return mutate


def _insert_after(
    kind: str, task: int, make: Callable[[dict[str, Any]], dict[str, Any]], n: int = 0
):
    def mutate(events: Events) -> Events:
        i = _find(events, task, kind, n)
        new = make(copy.deepcopy(events[i]))
        for later in events[i + 1 :]:
            later["id"] += 1
        new["id"] = events[i]["id"] + 1
        events.insert(i + 1, new)
        return events

    return mutate


def _earlier(seconds: float) -> Callable[[str], str]:
    return lambda ts: to_iso(from_iso(ts) - timedelta(seconds=seconds))


_DROP = object()

MUTATIONS: dict[str, Callable[[Events], Events]] = {
    "done by another actor": _edit("status", 1, where={"to": "done"}, actor="intruder"),
    "done without a cause": _edit("status", 1, where={"to": "done"}, cause=_DROP),
    "status from the wrong state": _edit(
        "status", 2, where={"to": "blocked"}, **{"from": "queued"}
    ),
    "unknown status cause": _edit("status", 2, where={"to": "failed"}, cause="magic"),
    "terminal report without release": _drop("released", 1, reason="done"),
    "claim without expiry": _edit("claimed", 1, expires_at=_DROP),
    "claim without a live lease": _edit("claimed", 1, 1, expires_at="2000-01-01T00:00:00.000000Z"),
    "claim skips a generation": _edit("claimed", 1, 1, generation=5),
    "claim bound to an old revision": _edit("claimed", 1, 1, revision=1),
    "claim without its revision": _edit("claimed", 3, revision=_DROP),
    "boolean generation": _edit("claimed", 3, generation=True),
    "takeover by a worker": _edit("force_takeover", 2, actor="b"),
    "takeover names the wrong evictee": _edit("force_takeover", 2, evicted="a"),
    "claim over an unreported expiry": _drop("lease_expired", 1),
    "expiry reported twice": _duplicate("lease_expired", 3),
    "expiry of someone else's lease": _edit("lease_expired", 1, holder="b"),
    "expiry recorded by a worker": _edit("lease_expired", 3, actor="a"),
    "renewal shortens the lease": _edit("renewed", 1, expires_at="2000-01-01T00:00:00.000000Z"),
    "stale progress applied": _edit("fence_rejected", 1, type="progress", generation=1, percent=90),
    "reopen without revoking": _drop("revoked", 2),
    "revocation of the wrong holder": _edit("revoked", 3, holder="b"),
    "review by a worker": _edit("reviewed", 1, actor="b"),
    "review names the wrong generation": _edit("reviewed", 1, generation=1),
    "unknown event type": _edit("note", 1, type="teleported"),
    "created twice": _duplicate("created", 2),
    "event before created": _edit("created", 3, type="note", text="hi"),
    "time goes backwards": _edit("renewed", 1, ts=_earlier(3600)),
    "claim companion missing": _drop("status", 3, cause="claim"),
    "expiry companion missing": _drop("status", 3, cause="lease_expired"),
    "artifact by a non-holder": _edit("artifact", 1, actor="a"),
    "artifact without a generation": _edit("artifact", 1, generation=_DROP),
    "release by a non-holder": _edit("released", 3, where={"reason": "released"}, actor="a"),
    "worker note without a token during a lease": _edit(
        "note", 1, where={"text": "working on v2"}, generation=None
    ),
    "acknowledged a revision that is not current": _edit("acknowledged", 1, revision=1),
    "acknowledgement keeps the old generation": _edit("acknowledged", 1, generation=1),
    "acknowledgement by the old generation of someone else": _edit(
        "acknowledged", 1, previous_generation=0
    ),
    "done without a presented revision": _edit(
        "status", 1, where={"to": "done"}, presented_revision=_DROP
    ),
    "done of an old revision": _edit("status", 1, where={"to": "done"}, presented_revision=1),
    "second live owner": _insert_after(
        "claimed",
        1,
        lambda e: {**e, "actor": "c", "data": {**e["data"], "generation": 2}},
    ),
    "malformed data": _edit("note", 1, where={"text": "manager comment"}, text=7),
}


@pytest.mark.parametrize("name", list(MUTATIONS))
def test_every_mutation_is_caught(name: str) -> None:
    mutated = MUTATIONS[name](copy.deepcopy(CANONICAL))
    result = run(mutated)
    assert not all(result.values()), f"{name} was not caught: {result}"


# Rejections are excluded: anyone may be rejected, so their actor carries no authority.
ACTED = [
    i for i, e in enumerate(CANONICAL) if e["type"] not in {"claim_rejected", "fence_rejected"}
]


@pytest.mark.parametrize("index", ACTED)
def test_an_intruding_actor_is_caught_anywhere(index: int) -> None:
    event = CANONICAL[index]
    mutated = copy.deepcopy(CANONICAL)
    mutated[index]["actor"] = "intruder"
    assert not all(run(mutated).values()), event


@pytest.mark.parametrize(
    "field", ["status", "revision", "generation", "lease_owner", "generation_holder", "progress"]
)
def test_snapshot_mismatches_are_caught(field: str) -> None:
    snapshots = {tid: snapshot_of(t) for tid, t in SNAPSHOTS.items()}
    snapshots[1][field] = {"status": "queued", "lease_owner": "zed"}.get(field, 99)
    assert run(CANONICAL, snapshots)["snapshot_matches"] is False
    assert run(CANONICAL, snapshots)["well_formed_history"] is True


def test_missing_client_rejection_is_caught() -> None:
    extra = [*REJECTIONS, {"task_id": 1, "agent": "c", "presented_generation": 9}]
    assert run(CANONICAL, client_rejections=extra)["no_fenced_write_applied"] is False
    assert (
        run(CANONICAL, client_rejections=[*REJECTIONS, REJECTIONS[0]])["no_fenced_write_applied"]
        is False
    )


def test_unreadable_events_are_rejected_explicitly() -> None:
    broken = [*copy.deepcopy(CANONICAL), {"id": "x", "task_id": 1}]
    checks = check_invariants(broken, managers=[MANAGER.name])
    assert not all_ok(checks)
    assert "unreadable" in next(c for c in checks if c.name == "well_formed_history").detail


def test_problem_lists_are_truncated() -> None:
    mutated = copy.deepcopy(CANONICAL)
    for e in mutated:
        if e["type"] == "note":
            e["type"] = "teleported"
    for _ in range(6):
        mutated = _duplicate("created", 3)(mutated)
    checks = check_invariants(mutated, managers=[MANAGER.name])
    detail = next(c for c in checks if c.name == "well_formed_history").detail
    assert "more)" in detail


# -- N6: the reviewer's mutations, and the fields the checker now tracks ---------------------

ZEROS = "0" * 64


def _shift(kind: str, task: int, key: str, seconds: float, n: int = 0, **where: Any):
    def mutate(events: Events) -> Events:
        i = _find(events, task, kind, n, **where)
        events[i]["data"][key] = to_iso(
            from_iso(events[i]["data"][key]) + timedelta(seconds=seconds)
        )
        return events

    return mutate


def _same_id_as(task: int, kind: str, other_task: int, other_kind: str):
    def mutate(events: Events) -> Events:
        events[_find(events, task, kind)]["id"] = events[_find(events, other_task, other_kind)][
            "id"
        ]
        return events

    return mutate


N6_MUTATIONS: dict[str, Callable[[Events], Events]] = {
    "claim digest replaced": _edit("claimed", 1, sha256=ZEROS),
    "acknowledgement digest replaced": _edit("acknowledged", 1, sha256=ZEROS),
    "completion digest replaced": _edit("status", 1, where={"to": "done"}, sha256=ZEROS),
    "verdict digest replaced": _edit("reviewed", 1, sha256=ZEROS),
    "completion without its revision": _edit("status", 1, where={"to": "done"}, revision=_DROP),
    "duplicate event id across tasks": _same_id_as(2, "claimed", 1, "claimed"),
    "non-numeric progress": _edit("progress", 1, percent="oops"),
    "progress over 100": _edit("progress", 1, percent=140),
    "negative generation": _edit("renewed", 1, generation=-1),
    "unparseable deadline": _edit("renewed", 1, expires_at="soon"),
    "claim deadline does not match its ttl": _shift("claimed", 1, "expires_at", 5, 1),
    "renewal deadline beyond now + ttl": _shift("renewed", 1, "expires_at", 3600),
    "expiry names another deadline": _shift("lease_expired", 3, "expired_at", -2),
    "unknown expiry policy": _edit("lease_expired", 3, policy="vanish"),
    "expiry moves to the wrong status": _edit(
        "status", 3, where={"cause": "lease_expired"}, to="blocked"
    ),
    "expiry status with another generation": _edit(
        "status", 3, where={"cause": "lease_expired"}, generation=900
    ),
    "acknowledgement moves the deadline": _shift("acknowledged", 1, "expires_at", 30),
    "unknown status cause vocabulary": _edit("status", 2, where={"to": "blocked"}, cause="magic"),
}


@pytest.mark.parametrize("name", list(N6_MUTATIONS))
def test_every_n6_mutation_is_caught_without_raising(name: str) -> None:
    mutated = N6_MUTATIONS[name](copy.deepcopy(CANONICAL))
    result = run(mutated)  # never raises
    assert not all(result.values()), f"{name} was not caught: {result}"


def test_an_expiry_rewritten_to_failed_is_caught_even_with_a_matching_snapshot() -> None:
    """The reviewer's sequence: expiry -> failed with generation 900, snapshot to match."""
    clock = FakeClock()
    repo = SqliteRepository(":memory:")
    try:
        svc = DispatchService(repo, clock, default_ttl=60, max_ttl=3600)
        task_id = svc.create_task(MANAGER, "t", "b").id
        svc.claim(A, task_id, ttl_seconds=5)
        clock.advance(6)
        svc.reap_expired()
        events = [EventOut.build(e).model_dump(mode="json") for e in repo.iter_events()]
        snapshot = snapshot_of(svc.get_task(task_id))
    finally:
        repo.close()
    assert all_ok(check_invariants(events, managers=[MANAGER.name], snapshots={task_id: snapshot}))
    i = _find(events, task_id, "status", cause="lease_expired")
    events[i]["data"].update(to="failed", generation=900)
    snapshot.update(status="failed")
    checks = check_invariants(events, managers=[MANAGER.name], snapshots={task_id: snapshot})
    assert not all_ok(checks)


def test_a_done_by_the_wrong_actor_fails_the_named_check() -> None:
    mutated = _edit("status", 1, where={"to": "done"}, n=1, actor="b")(copy.deepcopy(CANONICAL))
    assert run(mutated)["done_by_newest_generation"] is False


def test_the_board_policy_is_enforced_when_given() -> None:
    checks = check_invariants(
        CANONICAL,
        managers=[MANAGER.name],
        client_rejections=REJECTIONS,
        snapshots=SNAPSHOTS,
        expiry_policy="block",
    )
    assert next(c for c in checks if c.name == "lease_expired_once").ok is False


@pytest.mark.parametrize("field", ["claimed_sha256", "lease_expires_at", "completed_sha256"])
def test_new_snapshot_fields_are_compared(field: str) -> None:
    snapshots = {tid: snapshot_of(t) for tid, t in SNAPSHOTS.items()}
    target = next(tid for tid, s in snapshots.items() if s[field] is not None)
    snapshots[target][field] = (
        ZEROS if field != "lease_expires_at" else from_iso("2000-01-01T00:00:00.000000Z")
    )
    assert run(CANONICAL, snapshots)["snapshot_matches"] is False
