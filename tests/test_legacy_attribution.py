"""Completions from before the completion record are legacy and never verified (R2, R10).

The fixtures are databases written by the first release (schema 1), by the second release
(schema 3) and by the third release after upgrading the second release's database (schema 6);
see ``tests/fixtures/legacy/make_fixtures.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dispatchboard.api import create_app
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.clock import FakeClock
from dispatchboard.config import Settings
from dispatchboard.evals import compute_metrics
from dispatchboard.models import Event, EventFormats, ReviewVerdict, TaskFilter, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants
from dispatchboard.storage.sqlite import SqliteRepository

from .conftest import ALICE, MANAGER

FIXTURES = Path(__file__).parent / "fixtures" / "legacy"
LATER = datetime(2025, 3, 1, tzinfo=UTC)  # after every fixture event


def load(name: str, tmp_path: Path) -> Path:
    path = tmp_path / f"{name}.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript((FIXTURES / f"{name}.sql").read_text(encoding="utf-8"))
    finally:
        conn.close()
    return path


@pytest.fixture
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SqliteRepository]:
    repo = SqliteRepository(load(request.param, tmp_path))
    yield repo
    repo.close()


def by_title(repo: SqliteRepository, title: str) -> int:
    tasks, _ = repo.list_tasks(TaskFilter(limit=500))
    return next(t.id for t in tasks if t.title == title)


def replay(repo: SqliteRepository) -> None:
    tasks, _ = repo.list_tasks(TaskFilter(limit=500))
    checks = check_invariants(
        repo.iter_events(),
        managers=[MANAGER.name],
        snapshots={t.id: t for t in tasks},
        formats=repo.event_formats(),
    )
    assert all_ok(checks), [c for c in checks if not c.ok]


def metrics(repo: SqliteRepository) -> Any:
    return compute_metrics(repo.iter_events(), legacy_through=repo.event_formats().second_through)


def verified_accepts(repo: SqliteRepository) -> int:
    return sum(a.accepted for a in metrics(repo).agents)


@pytest.mark.parametrize("board", ["v3"], indirect=True)
def test_the_drift_sequence_is_legacy_and_unverified(board: SqliteRepository) -> None:
    """Second release: done on revision 1, brief edited to 2 without a reopen, then accepted."""
    drift = board.get_task(by_title(board, "drift"))
    assert drift is not None
    assert (drift.status, drift.revision, drift.completed_revision) == (TaskStatus.DONE, 2, 1)
    assert drift.review_state is ReviewVerdict.ACCEPTED
    assert drift.completion_attribution == "legacy"
    assert not drift.verified
    assert board.event_formats() == EventFormats(first_through=1, second_through=48)
    report = metrics(board)
    assert verified_accepts(board) == 0
    assert report.legacy_reviews == {"accepted": 2}
    assert report.evidence_checks == {"accepted": 1}
    replay(board)


@pytest.mark.parametrize("board", ["v1"], indirect=True)
def test_an_unversioned_first_release_completion_stays_unverified(
    board: SqliteRepository,
) -> None:
    """First release: a grant on revision 1, the brief moved to 2, then an unversioned done.
    Its revision is only inferred, so even a verdict given now is not verified quality."""
    task_id = by_title(board, "done after a revision under the grant")
    task = board.get_task(task_id)
    assert task is not None
    assert (task.status, task.completed_revision, task.completion_attribution) == (
        TaskStatus.DONE,
        2,
        "legacy",
    )
    assert board.event_formats() == EventFormats(first_through=26, second_through=26)
    service = DispatchService(board, FakeClock(LATER))
    reviewed = service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="looks fine",
        expected_completion=task.completion_event_id,
    )
    assert reviewed.review_state is ReviewVerdict.ACCEPTED
    assert not reviewed.verified
    assert verified_accepts(board) == 0
    assert metrics(board).legacy_reviews == {"accepted": 1}
    replay(board)


@pytest.mark.parametrize("board", ["v6"], indirect=True)
def test_a_board_already_at_schema_6_gets_the_attribution(board: SqliteRepository) -> None:
    drift = board.get_task(by_title(board, "drift"))
    modern = board.get_task(by_title(board, "third release: reviewed"))
    assert drift is not None
    assert modern is not None
    assert (drift.completion_attribution, drift.verified) == ("legacy", False)
    assert (modern.completion_attribution, modern.verified) == ("recorded", True)
    assert verified_accepts(board) == 1  # only the third release's own review
    replay(board)


@pytest.mark.parametrize("board", ["v6-reviews"], indirect=True)
def test_an_upgraded_acceptance_by_another_trusted_check_is_an_override(
    board: SqliteRepository,
) -> None:
    """The third release accepted a ``trusted:unit`` task on check ``other``; after the upgrade
    the model, the metrics and strict replay all refuse to call it verified."""
    task = board.get_task(by_title(board, "third release: trusted by another check"))
    assert task is not None
    assert (task.acceptance, task.completion_attribution) == ("trusted:unit", "recorded")
    assert task.review_state is ReviewVerdict.ACCEPTED
    assert task.review_method == "manager_override"
    assert not task.verified
    report = metrics(board)
    assert verified_accepts(board) == 0
    assert report.overrides == 1
    checks = check_invariants(
        board.get_events(task_id=task.id), managers=[MANAGER.name], formats=board.event_formats()
    )
    assert not all_ok(checks)  # replay: check "other" does not satisfy "unit"


@pytest.mark.parametrize("board", ["v6-reviews"], indirect=True)
def test_a_replayed_outcome_stored_before_attribution_is_not_verified(
    board: SqliteRepository,
) -> None:
    """The third release stored this keyed review's outcome without an attribution field: the
    replay must not report a verified completion the board itself calls legacy."""
    task = board.get_task(1)
    assert task is not None
    assert (task.completion_attribution, task.verified) == ("legacy", False)
    service = DispatchService(board, FakeClock(LATER))
    outcome = service.review_idempotent(
        MANAGER,
        1,
        "accepted",
        reason="ok",
        expected_completion=task.completion_event_id,
        idempotency_key="review-1",
    )
    assert outcome.replayed
    assert outcome.current is not None
    current = outcome.current
    assert (current.completion_attribution, current.verified) == ("legacy", False)
    assert (outcome.task.completion_attribution, outcome.task.verified) == ("legacy", False)


@pytest.mark.parametrize("board", ["v3", "v6"], indirect=True)
def test_direct_metrics_need_the_format_boundary(board: SqliteRepository) -> None:
    """A direct ``compute_metrics(events)`` call cannot silently treat legacy verdicts as
    verified: the boundary is a required argument."""
    with pytest.raises(TypeError):
        compute_metrics(board.iter_events())  # type: ignore[call-arg]
    expected = {"v3": 0, "v6": 1}[Path(board.path).stem]
    assert verified_accepts(board) == expected


@pytest.mark.parametrize("board", ["v3"], indirect=True)
def test_the_api_shows_legacy_completions_as_unverified(board: SqliteRepository) -> None:
    path = board.path
    board.close()
    app = create_app(Settings(db_path=path, tokens=TokenRegistry.demo()), start_background=False)
    with TestClient(app) as http:
        headers = {"Authorization": f"Bearer {demo_token('planner')}"}
        items = http.get("/api/tasks?limit=50", headers=headers).json()["items"]
        drift = next(t for t in items if t["title"] == "drift")
        assert (drift["completion_attribution"], drift["verified"]) == ("legacy", False)
        assert drift["review_state"] == "accepted"
        report = http.get("/api/metrics", headers=headers).json()
        assert sum(a["accepted"] for a in report["agents"]) == 0
        assert report["legacy_reviews"] == {"accepted": 2}


def test_new_completions_are_recorded(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "t", "v1").id
    gen = service.claim(ALICE, task_id).generation
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    assert done.completion_attribution == "recorded"
    accepted = service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="ok",
        expected_completion=done.completion_event_id,
    )
    assert accepted.verified
    reopened = service.revise_task(
        MANAGER,
        task_id,
        "t",
        "v2",
        expected_revision=1,
        reopen=True,
        expected_completion=done.completion_event_id,
    )
    assert reopened.completion_attribution is None


# -- R10: each event format gets only its own exemptions -------------------------------------


def _modern_history(service: DispatchService) -> list[Event]:
    task_id = service.create_task(MANAGER, "t", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    return service.get_events(task_id)


def _without(events: list[Event], kind: str, *fields: str) -> list[Event]:
    out = []
    for ev in events:
        if ev.type.value == kind and (kind != "status" or ev.data.get("to") == "done"):
            ev = Event(
                ev.id,
                ev.task_id,
                ev.ts,
                ev.actor,
                ev.type,
                {k: v for k, v in ev.data.items() if k not in fields},
            )
        out.append(ev)
    return out


def _ok(events: list[Event], formats: EventFormats) -> bool:
    return all_ok(check_invariants(events, managers=[MANAGER.name], formats=formats))


def test_each_format_exempts_only_what_it_lacked(service: DispatchService) -> None:
    events = _modern_history(service)
    last = events[-1].id
    current, second, first = EventFormats(0, 0), EventFormats(0, last), EventFormats(last, last)
    assert _ok(events, current)
    # a done without its presented revision and digest: second-release shape only
    shape2 = _without(events, "status", "presented_revision", "sha256", "claimed_revision")
    assert not _ok(shape2, current)
    assert _ok(shape2, second)
    # a done without any revision: first-release shape only
    shape1 = _without(shape2, "status", "revision")
    assert not _ok(shape1, second)
    assert _ok(shape1, first)
    # a grant without its revision: first-release shape only
    grant1 = _without(events, "claimed", "revision", "sha256")
    assert not _ok(grant1, current)
    assert not _ok(grant1, second)
    assert _ok(grant1, first)
