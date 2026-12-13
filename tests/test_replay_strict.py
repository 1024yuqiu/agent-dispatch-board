"""Strict replay (R9): each of the reviewer's mutations of a valid history is rejected, and
malformed input becomes a failed check, never an exception."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from dispatchboard.acceptance import TrustedCheck
from dispatchboard.models import ReviewVerdict, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants

from .conftest import ALICE, MANAGER

SHA = "9" * 64


def _dicts(service: DispatchService) -> list[dict[str, Any]]:
    return [
        {
            "id": e.id,
            "task_id": e.task_id,
            "ts": e.ts.isoformat(),
            "actor": e.actor,
            "type": e.type.value,
            "data": dict(e.data),
        }
        for e in service.repo.get_events()
    ]


def _trusted(service: DispatchService) -> list[dict[str, Any]]:
    task_id = service.create_task(MANAGER, "t", "v1", acceptance="trusted:unit").id
    gen = service.claim(ALICE, task_id).generation
    service.add_artifact(ALICE, task_id, gen, name="r", uri="artifact://r", sha256=SHA)
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="ok",
        expected_completion=done.completion_event_id,
        trusted_check=TrustedCheck("unit", SHA, "pytest", 0),
    )
    return _dicts(service)


def _evidence(service: DispatchService) -> list[dict[str, Any]]:
    task_id = service.create_task(MANAGER, "t", "v1", acceptance="evidence:artifact-sha256").id
    gen = service.claim(ALICE, task_id).generation
    service.add_artifact(ALICE, task_id, gen, name="r", uri="artifact://r", sha256=SHA)
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    service.run_acceptance_check(MANAGER, task_id, expected_completion=done.completion_event_id)
    return _dicts(service)


def _acked(service: DispatchService) -> list[dict[str, Any]]:
    task_id = service.create_task(MANAGER, "t", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "t", "v2", expected_revision=1)
    service.acknowledge(ALICE, task_id, gen, 2)
    return _dicts(service)


def _failed(events: list[Any]) -> set[str]:
    return {c.name for c in check_invariants(events, managers=[MANAGER.name]) if not c.ok}


def _edit(events: list[dict[str, Any]], kind: str, fn: Callable[[dict[str, Any]], None]) -> None:
    target = next(e for e in events if e["type"] == kind)
    fn(target["data"])


def _check(d: dict[str, Any]) -> dict[str, Any]:
    check: dict[str, Any] = d["check"]
    return check


MUTATIONS: dict[str, tuple[Callable[[DispatchService], list[dict[str, Any]]], str, Any]] = {
    "both digests removed": (
        _trusted,
        "reviewed",
        lambda d: _check(d)["artifact"].pop("sha256"),
    ),
    "check name and command removed": (
        _trusted,
        "reviewed",
        lambda d: [_check(d).pop("name"), _check(d).pop("command")],
    ),
    "evidence ids that are not the completion's": (
        _evidence,
        "reviewed",
        lambda d: d.__setitem__("evidence", [999999]),
    ),
    "acknowledgement names another previous revision": (
        _acked,
        "acknowledged",
        lambda d: d.__setitem__("previous_revision", 900),
    ),
    "claim without ttl_seconds": (_acked, "claimed", lambda d: d.pop("ttl_seconds")),
    "evidence artifact without its digest": (_evidence, "artifact", lambda d: d.pop("sha256")),
    "evidence artifact with a malformed digest": (
        _evidence,
        "artifact",
        lambda d: d.__setitem__("sha256", "not-a-digest"),
    ),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_each_mutation_fails_the_history(service: DispatchService, name: str) -> None:
    build, kind, mutate = MUTATIONS[name]
    events = build(service)
    assert _failed(events) == set(), name  # the unmutated history is valid
    _edit(events, kind, mutate)
    if name == "both digests removed":  # the artifact loses its digest too
        _edit(events, "artifact", lambda d: d.pop("sha256"))
    assert _failed(events), name


def test_malformed_events_snapshots_and_times_are_failed_checks(
    service: DispatchService,
) -> None:
    events: list[Any] = _acked(service)
    assert "well_formed_history" in _failed([*events, ["not", "an", "event"]])
    assert "well_formed_history" in _failed([*events, 42])
    huge = [dict(e) for e in events]
    huge[-1] = {**huge[-1], "ts": "9999-12-31T23:59:59-23:59"}  # overflows when made UTC
    assert "well_formed_history" in _failed(huge)
    deadline = [dict(e) for e in events]
    claim = next(e for e in deadline if e["type"] == "claimed")
    claim["data"] = {**claim["data"], "expires_at": "9999-12-31T23:59:59-23:59"}
    assert _failed(deadline)
    for snapshot in (42, "x", ["a"], {"lease": 5}):
        checks = check_invariants(events, managers=[MANAGER.name], snapshots={1: snapshot})
        assert not all_ok(checks), snapshot


def test_a_renewal_without_its_ttl_cannot_extend_the_lease(service: DispatchService) -> None:
    """The renewal's TTL is removed and its deadline pushed out, so that a completion after the
    genuine deadline would look as if it came while the lease was live."""
    service.create_task(MANAGER, "t", "v1")
    service.claim(ALICE, 1, ttl_seconds=60)
    service.renew(ALICE, 1, 1, ttl_seconds=60)
    service.report_status(ALICE, 1, 1, TaskStatus.DONE, revision=1)
    events = service.get_events(1)
    assert all_ok(check_invariants(events, managers=[MANAGER.name]))
    renewal = next(i for i, e in enumerate(events) if e.type.value == "renewed")
    events[renewal].data.pop("ttl_seconds")
    late = events[renewal].ts + timedelta(seconds=180)
    events[renewal].data["expires_at"] = late.strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(renewal + 1, len(events)):
        events[i] = replace(events[i], ts=events[i].ts + timedelta(seconds=120))
    checks = check_invariants(events, managers=[MANAGER.name], snapshots={1: service.get_task(1)})
    assert not all_ok(checks)
