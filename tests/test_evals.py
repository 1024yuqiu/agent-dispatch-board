"""Evaluation metrics on a tiny hand-built event log with known answers."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dispatchboard.evals import compute_metrics, percentile, to_json, to_markdown
from dispatchboard.models import Event, EventType

T0 = datetime(2025, 1, 6, 9, 0, tzinfo=UTC)


def ev(task: int, minute: float, actor: str, kind: str, **data: Any) -> Event:
    # ids are renumbered by build_log()
    return Event(0, task, T0 + timedelta(minutes=minute), actor, EventType(kind), data)


def status(task: int, minute: float, actor: str, frm: str, to: str, **extra: Any) -> Event:
    return ev(task, minute, actor, "status", **{"from": frm, "to": to, **extra})


def build_log() -> list[Event]:
    log = [
        # task 1: A finishes on the first pass in 11 minutes
        ev(1, 0, "planner", "created", revision=1),
        ev(1, 1, "a", "claimed", generation=1),
        status(1, 1, "a", "queued", "running", cause="claim"),
        status(1, 11, "a", "running", "done", cause="report", generation=1),
        # task 2: A's done is reopened; B blocks once, then finishes at minute 30
        ev(2, 0, "planner", "created", revision=1),
        ev(2, 2, "a", "claimed", generation=1),
        status(2, 2, "a", "queued", "running", cause="claim"),
        status(2, 5, "a", "running", "done", cause="report", generation=1),
        status(2, 20, "planner", "done", "queued", cause="reopen"),
        ev(2, 21, "b", "claimed", generation=2),
        status(2, 21, "b", "queued", "running", cause="claim"),
        status(2, 22, "b", "running", "blocked", cause="report", generation=2),
        status(2, 23, "b", "blocked", "running", cause="report", generation=2),
        status(2, 30, "b", "running", "done", cause="report", generation=2),
        # task 3: A loses a claim race, B's lease expires, A takes over and fails; B is fenced
        ev(3, 0, "planner", "created", revision=1),
        ev(3, 1, "b", "claimed", generation=1),
        status(3, 1, "b", "queued", "running", cause="claim"),
        ev(3, 2, "a", "claim_rejected", reason="held_by_other"),
        ev(3, 12, "system", "lease_expired", holder="b", generation=1),
        status(3, 12, "system", "running", "queued", cause="lease_expired"),
        ev(3, 13, "a", "claimed", generation=2),
        status(3, 13, "a", "queued", "running", cause="claim"),
        ev(3, 14, "b", "fence_rejected", reason="stale_generation"),
        status(3, 15, "a", "running", "failed", cause="report", generation=2),
        # task 4: a manager moves B's task to A, who finishes at minute 40
        ev(4, 0, "planner", "created", revision=1),
        ev(4, 1, "b", "claimed", generation=1),
        status(4, 1, "b", "queued", "running", cause="claim"),
        ev(4, 3, "planner", "force_takeover", evicted="b", new_owner="a", generation=2),
        status(4, 40, "a", "running", "done", cause="report", generation=2),
    ]
    return [replace(e, id=i) for i, e in enumerate(log, start=1)]


def test_known_answers() -> None:
    report = compute_metrics(build_log(), legacy_through=0)
    by = {m.agent: m for m in report.agents}
    assert set(by) == {"a", "b"}
    a, b = by["a"], by["b"]

    assert (a.claimed, a.done, a.completed, a.failed) == (4, 3, 2, 1)
    assert (a.first_pass, a.reworked, a.blocked) == (2, 1, 0)
    assert (a.claim_conflicts, a.fenced_writes, a.lease_expiries, a.evicted) == (1, 0, 0, 0)
    assert a.completion_rate == 0.5
    assert a.first_pass_rate == 0.5
    assert a.rework_rate == pytest.approx(1 / 3, abs=1e-4)
    assert a.blocked_rate == 0.0
    assert a.n_timed == 2
    assert a.median_minutes_to_done == 25.5
    assert a.p90_minutes_to_done == 37.1

    assert (b.claimed, b.done, b.completed, b.failed) == (3, 1, 1, 0)
    assert (b.first_pass, b.reworked, b.blocked) == (1, 0, 1)
    assert (b.claim_conflicts, b.fenced_writes, b.lease_expiries, b.evicted) == (0, 1, 1, 1)
    assert b.completion_rate == pytest.approx(1 / 3, abs=1e-4)
    assert b.rework_rate == 0.0
    assert b.blocked_rate == pytest.approx(1 / 3, abs=1e-4)
    assert b.median_minutes_to_done == 30.0
    assert b.p90_minutes_to_done == 30.0

    assert report.tasks == 4
    assert report.final_status == {"done": 3, "failed": 1}
    assert report.event_totals["status"] == 15
    assert report.last_event_id == len(build_log())
    assert report.agents[0].agent == "a"  # sorted by claimed, descending


def test_empty_log() -> None:
    report = compute_metrics([], legacy_through=0)
    assert report.agents == []
    assert report.tasks == 0
    assert report.first_event_at is None
    assert "0 tasks" in to_markdown(report)


def test_percentile() -> None:
    assert percentile([], 50) is None
    assert percentile([7.0], 90) == 7.0
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([1, 2, 3, 4, 5], 50) == 3
    assert percentile([10, 20], 90) == pytest.approx(19.0)
    assert percentile([3, 1, 2], 0) == 1
    assert percentile([3, 1, 2], 100) == 3
    with pytest.raises(ValueError, match="between"):
        percentile([1], 101)


def test_renderers() -> None:
    report = compute_metrics(build_log(), legacy_through=0)
    data = json.loads(to_json(report))
    assert data["agents"][0]["agent"] == "a"
    assert data["final_status"] == {"done": 3, "failed": 1}
    md = to_markdown(report)
    assert md.startswith("# Agent evaluation report")
    assert "| a | 4 | 2 | 50.0% | 50.0% | 33.3% | 0.0% | 25.5 | 37.1 | 1 | 0 | 0 |" in md
    assert "| b | 3 | 1 | 33.3% |" in md
    assert "| done | 3 |" in md
