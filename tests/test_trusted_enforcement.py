"""A trusted-check requirement is enforced; overrides and evidence observations stay apart (R3).

Written against names that already existed before this change, so it runs on the parent commit.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dispatchboard.acceptance import TrustedCheck
from dispatchboard.errors import Conflict, ValidationFailed
from dispatchboard.evals import compute_metrics
from dispatchboard.models import Event, ReviewVerdict, TaskFilter, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import check_invariants
from dispatchboard.storage.sqlite import SqliteRepository

from .conftest import ALICE, MANAGER

SHA = "d" * 64


def replay(service: DispatchService, events: list[Event] | None = None) -> list[str]:
    tasks, _ = service.list_tasks()
    checks = check_invariants(
        service.repo.iter_events() if events is None else events,
        managers=[MANAGER.name],
        snapshots=None if events is not None else {t.id: t for t in tasks},
    )
    return [f"{c.name}: {c.detail}" for c in checks if not c.ok]


def done_with_artifact(service: DispatchService, acceptance: str) -> tuple[int, int]:
    task_id = service.create_task(MANAGER, "Fix it", "v1", acceptance=acceptance).id
    gen = service.claim(ALICE, task_id).generation
    service.add_artifact(ALICE, task_id, gen, name="result", uri="artifact://r", sha256=SHA)
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    assert done.completion_event_id is not None
    return task_id, done.completion_event_id


def check(name: str, exit_code: int = 0) -> TrustedCheck:
    return TrustedCheck(name=name, artifact_sha256=SHA, command="pytest -q", exit_code=exit_code)


def test_a_check_based_acceptance_needs_the_required_check(service: DispatchService) -> None:
    task_id, completion = done_with_artifact(service, "trusted:unit")
    with pytest.raises(Conflict) as info:
        service.review(
            MANAGER,
            task_id,
            ReviewVerdict.ACCEPTED,
            reason="other check passed",
            expected_completion=completion,
            trusted_check=check("other"),
        )
    assert info.value.slug == "check-mismatch"
    assert service.get_task(task_id).review_state is None
    accepted = service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="unit passed",
        expected_completion=completion,
        trusted_check=check("unit"),
    )
    assert accepted.review_method is not None
    assert accepted.review_method.value == "trusted_check"
    assert accepted.verified
    assert replay(service) == []


def test_an_acceptance_without_the_required_check_is_an_override(
    service: DispatchService,
) -> None:
    task_id, completion = done_with_artifact(service, "trusted:unit")
    accepted = service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="urgent: shipped without the suite, checked by hand",
        expected_completion=completion,
    )
    assert accepted.review_method is not None
    assert accepted.review_method.value == "manager_override"
    assert not accepted.verified
    report = compute_metrics(service.repo.iter_events(), legacy_through=0)
    agent = next(a for a in report.agents if a.agent == ALICE.name)
    assert (agent.accepted, agent.reviewed, getattr(agent, "overridden", None)) == (0, 0, 1)
    assert replay(service) == []


def test_an_evidence_observation_leaves_the_review_slot_free(service: DispatchService) -> None:
    task_id, completion = done_with_artifact(service, "evidence:artifact-sha256")
    observed = service.run_acceptance_check(MANAGER, task_id, expected_completion=completion)
    assert observed.review_state is None
    assert getattr(observed, "evidence_state", None) is ReviewVerdict.ACCEPTED
    reviewed = service.review(
        MANAGER, task_id, ReviewVerdict.ACCEPTED, reason="read it", expected_completion=completion
    )
    assert reviewed.review_state is ReviewVerdict.ACCEPTED
    assert reviewed.verified
    # a later observation is recorded without touching the verdict
    again = service.run_acceptance_check(MANAGER, task_id, expected_completion=completion)
    assert (again.review_state, again.verified) == (ReviewVerdict.ACCEPTED, True)
    assert replay(service) == []


def test_a_failed_evidence_check_reopens_only_an_unjudged_completion(
    service: DispatchService,
) -> None:
    task_id = service.create_task(MANAGER, "t", "v1", acceptance="evidence:artifact-sha256").id
    gen = service.claim(ALICE, task_id).generation
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    reopened = service.run_acceptance_check(
        MANAGER, task_id, expected_completion=done.completion_event_id
    )
    assert reopened.status is TaskStatus.QUEUED
    revoked = [e for e in service.get_events(task_id) if e.type.value == "revoked"]
    assert revoked[-1].data["reason"] == "evidence_rejected"
    assert replay(service) == []


def test_the_suite_digest_is_bound_into_the_verdict(service: DispatchService) -> None:
    from dataclasses import replace

    task_id, completion = done_with_artifact(service, "trusted:unit")
    with pytest.raises(ValidationFailed):
        service.review(
            MANAGER,
            task_id,
            ReviewVerdict.ACCEPTED,
            reason="unit passed",
            expected_completion=completion,
            trusted_check=replace(check("unit"), suite_sha256="not-a-digest"),
        )
    service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="unit passed",
        expected_completion=completion,
        trusted_check=replace(check("unit"), suite_sha256="e" * 64),
    )
    reviewed = [e for e in service.get_events(task_id) if e.type.value == "reviewed"][-1]
    assert reviewed.data["check"]["suite_sha256"] == "e" * 64
    assert replay(service) == []


def test_replay_rejects_a_trusted_check_of_another_name(service: DispatchService) -> None:
    task_id, completion = done_with_artifact(service, "trusted:unit")
    service.review(
        MANAGER,
        task_id,
        ReviewVerdict.ACCEPTED,
        reason="unit passed",
        expected_completion=completion,
        trusted_check=check("unit"),
    )
    events = []
    for ev in service.get_events(task_id):
        if ev.type.value == "reviewed":
            data = dict(ev.data)
            data["check"] = {**data["check"], "name": "other"}
            ev = Event(ev.id, ev.task_id, ev.ts, ev.actor, ev.type, data)
        events.append(ev)
    problems = replay(service, events)
    assert any("requires 'unit'" in p for p in problems), problems


def test_the_upgrade_moves_old_evidence_verdicts_out_of_the_review_slot(tmp_path: Path) -> None:
    path = tmp_path / "v3.db"
    conn = sqlite3.connect(path)
    sql = Path(__file__).parent / "fixtures" / "legacy" / "v3.sql"
    conn.executescript(sql.read_text(encoding="utf-8"))
    conn.close()
    repo = SqliteRepository(path)
    try:
        tasks, _ = repo.list_tasks(TaskFilter(limit=50))
        checker = next(t for t in tasks if t.title == "checker")
        assert checker.review_state is None
        assert getattr(checker, "evidence_state", None) is ReviewVerdict.ACCEPTED
    finally:
        repo.close()
