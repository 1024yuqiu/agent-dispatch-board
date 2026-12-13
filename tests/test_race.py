"""Multi-process races: separate OS processes hammer one SQLite file."""

from __future__ import annotations

import multiprocessing as mp
import time
from collections import Counter, defaultdict
from typing import Any

import pytest

from dispatchboard.errors import ClaimRejected, DomainError
from dispatchboard.models import Actor, EventType, Role
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import check_invariants
from dispatchboard.storage.sqlite import SqliteRepository

from .conftest import MANAGER

PROCESSES = 16
ROUNDS = 25


def _contender(
    db_path: str, index: int, task_ids: list[int], barrier: Any, results: Any, ttl: float
) -> None:
    repo = SqliteRepository(db_path)
    service = DispatchService(repo, min_ttl=0.5, default_ttl=ttl)
    actor = Actor(f"proc-{index:02d}", Role.WORKER)
    try:
        for round_no, task_id in enumerate(task_ids):
            barrier.wait(timeout=60)
            try:
                task = service.claim(actor, task_id, ttl_seconds=ttl)
                results.put((round_no, actor.name, task.generation))
            except ClaimRejected:
                results.put((round_no, actor.name, None))
    finally:
        repo.close()


def _run_contenders(db_path: str, task_ids: list[int], ttl: float) -> list[tuple[int, str, Any]]:
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(PROCESSES)
    results = ctx.Queue()
    procs = [
        ctx.Process(target=_contender, args=(db_path, i, task_ids, barrier, results, ttl))
        for i in range(PROCESSES)
    ]
    for p in procs:
        p.start()
    out = [results.get(timeout=120) for _ in range(PROCESSES * len(task_ids))]
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0
    return out


@pytest.mark.slow
def test_sixteen_processes_one_winner_per_round(db_path: str) -> None:
    repo = SqliteRepository(db_path)
    service = DispatchService(repo)
    task_ids = [service.create_task(MANAGER, f"race {i}", "b").id for i in range(ROUNDS)]

    results = _run_contenders(db_path, task_ids, ttl=600)

    winners: dict[int, list[str]] = defaultdict(list)
    for round_no, agent, generation in results:
        if generation is not None:
            assert generation == 1
            winners[round_no].append(agent)
    assert sorted(winners) == list(range(ROUNDS))
    assert all(len(w) == 1 for w in winners.values()), winners

    for task_id, round_no in zip(task_ids, range(ROUNDS), strict=True):
        task = service.get_task(task_id)
        assert task.lease_owner == winners[round_no][0]
        counts = Counter(e.type for e in service.get_events(task_id))
        assert counts[EventType.CLAIMED] == 1
        assert counts[EventType.CLAIM_REJECTED] == PROCESSES - 1
    assert all(c.ok for c in check_invariants(repo.iter_events(), managers=[MANAGER.name]))
    repo.close()


@pytest.mark.slow
def test_racing_after_expiry_yields_one_expiry_and_one_new_owner(db_path: str) -> None:
    """All processes observe the same expired lease at once: one lease_expired, one winner."""
    repo = SqliteRepository(db_path)
    service = DispatchService(repo, min_ttl=0.5)
    task_ids = [service.create_task(MANAGER, f"expiry race {i}", "b").id for i in range(4)]
    for task_id in task_ids:
        service.claim(Actor("first-owner", Role.WORKER), task_id, ttl_seconds=0.5)
    time.sleep(0.6)

    results = _run_contenders(db_path, task_ids, ttl=600)

    per_round = Counter(r for r, _, gen in results if gen is not None)
    assert per_round == dict.fromkeys(range(len(task_ids)), 1)
    for task_id in task_ids:
        events = service.get_events(task_id)
        assert [e.type for e in events].count(EventType.LEASE_EXPIRED) == 1
        assert service.get_task(task_id).generation == 2
    assert all(c.ok for c in check_invariants(repo.iter_events(), managers=[MANAGER.name]))
    repo.close()


MIXED_ROLES = (
    *(f"claimer-{i:02d}" for i in range(12)),
    "reaper",
    "renewer",
    "stale-writer",
    "manager",
)


def _participant(db_path: str, role: str, task_ids: list[int], barrier: Any, results: Any) -> None:
    repo = SqliteRepository(db_path)
    service = DispatchService(repo, min_ttl=0.5)
    old_owner = Actor("first-owner", Role.WORKER)
    try:
        for task_id in task_ids:
            barrier.wait(timeout=60)
            try:
                if role.startswith("claimer"):
                    got = service.claim(Actor(role, Role.WORKER), task_id, ttl_seconds=600)
                    outcome: tuple[str, Any] = ("ok", got.generation)
                elif role == "reaper":
                    outcome = ("ok", service.reap_expired())
                elif role == "renewer":
                    outcome = ("ok", service.renew(old_owner, task_id, 1, ttl_seconds=600))
                elif role == "stale-writer":
                    outcome = ("ok", service.report_progress(old_owner, task_id, 1, percent=99))
                else:
                    got = service.force_takeover(
                        MANAGER, task_id, reason="race", new_owner="rescuer", ttl_seconds=600
                    )
                    outcome = ("ok", got.generation)
            except DomainError as exc:
                outcome = (type(exc).__name__, exc.extra.get("reason"))
            results.put((task_id, role, *outcome))
    finally:
        repo.close()


@pytest.mark.slow
def test_claims_reaper_renewal_stale_write_and_takeover_race(db_path: str) -> None:
    """Every kind of participant hits the same expired lease at once, in separate processes."""
    repo = SqliteRepository(db_path)
    service = DispatchService(repo, min_ttl=0.5)
    task_ids = [service.create_task(MANAGER, f"mixed race {i}", "b").id for i in range(6)]
    for task_id in task_ids:
        service.claim(Actor("first-owner", Role.WORKER), task_id, ttl_seconds=0.5)
    time.sleep(0.6)

    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(len(MIXED_ROLES))
    results = ctx.Queue()
    procs = [
        ctx.Process(target=_participant, args=(db_path, role, task_ids, barrier, results))
        for role in MIXED_ROLES
    ]
    for p in procs:
        p.start()
    out = [results.get(timeout=120) for _ in range(len(MIXED_ROLES) * len(task_ids))]
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    for task_id in task_ids:
        mine = {role: tuple(rest) for tid, role, *rest in out if tid == task_id}
        # the stale holder can neither renew nor write, whatever the interleaving
        for role in ("renewer", "stale-writer"):
            assert mine[role][0] == "FenceRejected", mine[role]
            assert mine[role][1] in {"lease_expired", "stale_generation"}
        assert mine["manager"][0] == "ok"
        winners = [r for r, v in mine.items() if r.startswith("claimer") and v[0] == "ok"]
        assert len(winners) <= 1
        losers = [v for r, v in mine.items() if r.startswith("claimer") and v[0] != "ok"]
        assert all(v == ("ClaimRejected", "held_by_other") for v in losers), mine

        events = service.get_events(task_id)
        after_setup = events[3:]  # created, claimed (first-owner), status
        kinds = [e.type.value for e in after_setup]
        assert kinds.count("lease_expired") == 1
        assert kinds[0] == "lease_expired"  # whoever came first observed the expiry
        grants = [e for e in after_setup if e.type.value in {"claimed", "force_takeover"}]
        assert [g.data["generation"] for g in grants] == list(range(2, 2 + len(grants)))
        assert len(grants) == 1 + len(winners)
        takeover = next(g for g in grants if g.type.value == "force_takeover")
        if winners and grants[0].type.value == "claimed":
            assert takeover.data["evicted"] == winners[0]  # claim first, then the takeover
        else:
            assert takeover.data["evicted"] is None  # takeover first; every claim was rejected
            assert not winners
        task = service.get_task(task_id)
        assert (task.lease_owner, task.generation) == ("rescuer", 1 + len(grants))
    tasks, _ = service.list_tasks()
    checks = check_invariants(
        repo.iter_events(), managers=[MANAGER.name], snapshots={t.id: t for t in tasks}
    )
    assert all(c.ok for c in checks), checks
    repo.close()
