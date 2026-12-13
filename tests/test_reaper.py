"""The reaper scans past tasks it cannot process and reports repeated failures (N15)."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from dispatchboard.api import create_app
from dispatchboard.api.observability import configure_logging
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.clock import FakeClock
from dispatchboard.config import Settings
from dispatchboard.models import TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository

from .conftest import ALICE, BOB, MANAGER


def _break(monkeypatch: pytest.MonkeyPatch, bad: set[int]) -> None:
    original = DispatchService._observe_expiry

    def flaky(
        self: DispatchService, uow: object, task: object, now: object, observer: str
    ) -> object:
        if getattr(task, "id", None) in bad and observer == "reaper":
            raise RuntimeError("corrupt row")
        return original(self, uow, task, now, observer)  # type: ignore[arg-type]

    monkeypatch.setattr(DispatchService, "_observe_expiry", flaky)


def test_a_persistently_failing_task_does_not_starve_the_ones_behind_it(
    service: DispatchService, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's sequence: two expired tasks, the earlier one broken, a page of one."""
    bad = service.create_task(MANAGER, "bad", "b").id
    good = service.create_task(MANAGER, "good", "b").id
    service.claim(ALICE, bad, ttl_seconds=5)
    clock.advance(1)
    service.claim(BOB, good, ttl_seconds=5)
    clock.advance(10)
    _break(monkeypatch, {bad})
    assert service.reap_expired(limit=1) == [good]
    assert service.get_task(good).status is TaskStatus.QUEUED
    assert service.reap_expired(limit=1) == []
    stats = service.reaper_stats()
    assert stats["failing_tasks"] == {str(bad): 2}
    assert stats["failures_total"] == 2
    assert stats["passes"] == 2
    monkeypatch.undo()
    # after two failures the task is retried with a backoff, then handled
    handled = [service.reap_expired(limit=1) for _ in range(3)]
    assert [bad] in handled
    assert service.reaper_stats()["failing_tasks"] == {}


def test_failures_filling_the_budget_do_not_starve_a_healthy_lease(
    service: DispatchService, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R12: two broken tasks fill a budget of two in every pass; the healthy expired lease
    behind them was never reached when each pass started from the beginning."""
    bad = [service.create_task(MANAGER, f"bad{i}", "b").id for i in range(2)]
    good = service.create_task(MANAGER, "good", "b").id
    for task_id in bad:
        service.claim(ALICE, task_id, ttl_seconds=5)
        clock.advance(1)
    service.claim(BOB, good, ttl_seconds=5)
    clock.advance(10)
    _break(monkeypatch, set(bad))
    seen: list[int] = []
    for _ in range(3):
        seen += service.reap_expired(limit=1, budget=2)
    assert seen == [good]
    assert service.get_task(good).status is TaskStatus.QUEUED
    assert service.reaper_stats()["failing_tasks"].keys() == {str(b) for b in bad}


def test_the_failure_gauge_forgets_a_task_resolved_elsewhere(
    service: DispatchService, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(ALICE, task_id, ttl_seconds=5)
    clock.advance(10)
    _break(monkeypatch, {task_id})
    assert service.reap_expired() == []
    assert service.reaper_stats()["failing_tasks"] == {str(task_id): 1}
    service.claim(BOB, task_id)  # a worker observes the expiry and takes the task
    assert service.reaper_stats()["failing_tasks"] == {}


def test_a_pass_stops_at_its_work_budget(service: DispatchService, clock: FakeClock) -> None:
    ids = [service.create_task(MANAGER, f"t{i}", "b").id for i in range(5)]
    for task_id in ids:
        service.claim(ALICE, task_id, ttl_seconds=5)
    clock.advance(6)
    first = service.reap_expired(limit=2, budget=3)
    assert first == ids[:3]
    assert service.reap_expired(limit=2, budget=3) == ids[3:]


def test_repeated_failures_are_a_metric_over_http(
    db_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    repo = SqliteRepository(db_path)
    app = create_app(
        Settings(db_path=db_path, tokens=TokenRegistry.demo()),
        repo=repo,
        clock=clock,
        start_background=False,
    )
    try:
        with TestClient(app) as http:
            service: DispatchService = app.state.service
            task_id = service.create_task(MANAGER, "bad", "b").id
            service.claim(ALICE, task_id, ttl_seconds=5)
            clock.advance(6)
            _break(monkeypatch, {task_id})
            service.reap_expired()
            body = http.get(
                "/api/metrics", headers={"Authorization": f"Bearer {demo_token('owl')}"}
            ).json()
            assert body["operations"]["reaper"]["failing_tasks"] == {str(task_id): 1}
    finally:
        repo.close()


def test_failures_are_captured_after_the_app_configured_logging(
    service: DispatchService,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    app_log: list[logging.LogRecord],
) -> None:
    """Independent of test order: the app's logging setup (no propagation) runs first here."""
    configure_logging("INFO")
    assert logging.getLogger("dispatchboard").propagate is False
    task_id = service.create_task(MANAGER, "bad", "b").id
    service.claim(ALICE, task_id, ttl_seconds=5)
    clock.advance(6)
    _break(monkeypatch, {task_id})
    service.reap_expired()
    record = next(r for r in app_log if "reaper failed" in r.getMessage())
    assert getattr(record, "task_id", None) == task_id
    assert getattr(record, "consecutive_failures", None) == 1
