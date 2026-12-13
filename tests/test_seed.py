"""The synthetic history generator: deterministic and invariant-preserving."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from dispatchboard.clock import FakeClock, SystemClock
from dispatchboard.evals import compute_metrics
from dispatchboard.models import Task, TaskFilter, TaskStatus
from dispatchboard.seed import (
    HISTORY_START,
    PROFILES,
    generate_history,
    run_live_crew,
    summarize,
)
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import check_invariants
from dispatchboard.storage.sqlite import SqliteRepository


def _history(path: Path, seed: int, n: int = 150) -> tuple[list[tuple[Any, ...]], list[Task]]:
    """The complete canonical history (every field of every event) and the final tasks."""
    repo = SqliteRepository(path)
    try:
        clock = FakeClock(HISTORY_START)
        summary = generate_history(DispatchService(repo, clock), clock, n_tasks=n, seed=seed)
        assert summary.tasks == n
        assert summary.final_status["running"] == 0
        assert "seeded" in summarize(summary)
        events = list(repo.iter_events())
        tasks, _ = repo.list_tasks(TaskFilter(order="id", limit=10_000))
        checks = check_invariants(events, managers=["planner"], snapshots={t.id: t for t in tasks})
        assert all(c.ok for c in checks), checks
        canonical = [
            (
                e.id,
                e.task_id,
                e.ts.isoformat(),
                e.actor,
                e.type.value,
                json.dumps(e.data, sort_keys=True),
            )
            for e in events
        ]
        return canonical, tasks
    finally:
        repo.close()


def test_history_is_deterministic_and_valid(tmp_path: Path) -> None:
    first = _history(tmp_path / "a.db", seed=42)
    second = _history(tmp_path / "b.db", seed=42)
    other = _history(tmp_path / "c.db", seed=7)
    assert first[0] == second[0]  # every event, field by field
    assert first[1] == second[1]  # every final task snapshot (Task is a frozen dataclass)
    assert first[0] != other[0]
    kinds = {e[4] for e in first[0]}
    assert {"reviewed", "revoked"} <= kinds  # the generator records review outcomes too


def test_history_exercises_every_profile(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "h.db")
    try:
        clock = FakeClock(HISTORY_START)
        generate_history(DispatchService(repo, clock), clock, n_tasks=400, seed=42)
        report = compute_metrics(repo.iter_events(), legacy_through=0)
        names = {m.agent for m in report.agents}
        assert names == {p.name for p in PROFILES}
        totals = report.event_totals
        for kind in ("claimed", "claim_rejected", "fence_rejected", "lease_expired", "revised"):
            assert totals.get(kind, 0) > 0, kind
        by = {m.agent: m for m in report.agents}
        # the profiles show up in the metrics
        assert by["gremlin"].lease_expiries > by["tortoise"].lease_expiries
        assert by["owl"].blocked_rate is not None
        assert by["owl"].blocked_rate > 0.1
        assert by["tortoise"].median_minutes_to_done > by["kestrel"].median_minutes_to_done
        # verified quality reflects the profiles: the sloppy agent is rejected more often
        assert by["kestrel"].reviewed > 0
        assert by["kestrel"].accepted_rate < by["tortoise"].accepted_rate  # type: ignore[operator]
    finally:
        repo.close()


def test_history_requires_the_fake_clock(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "x.db")
    try:
        with pytest.raises(ValueError, match="FakeClock"):
            generate_history(DispatchService(repo, SystemClock()), FakeClock(), n_tasks=1)
    finally:
        repo.close()


def test_live_crew_moves_tasks(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "live.db")
    try:
        service = DispatchService(repo, min_ttl=0.1)
        stop = threading.Event()
        thread = threading.Thread(
            target=run_live_crew,
            args=(service, stop),
            kwargs={"seconds_per_minute": 0.01, "per_day": 2000},
        )
        thread.start()
        deadline = time.time() + 20
        while time.time() < deadline and repo.counts_by_status()[TaskStatus.DONE] < 3:
            time.sleep(0.1)
        stop.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert repo.counts_by_status()[TaskStatus.DONE] >= 3
    finally:
        repo.close()
