"""Reopen and force name the state they act on, so a retried request cannot hit later work."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from dispatchboard.api import create_app
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.clock import FakeClock
from dispatchboard.config import Settings
from dispatchboard.errors import CompletionConflict, Conflict, PreconditionRequired
from dispatchboard.models import EventType, ReviewVerdict, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants

from .conftest import ALICE, BOB, MANAGER


def replay_ok(service: DispatchService) -> None:
    tasks, _ = service.list_tasks()
    checks = check_invariants(
        service.repo.iter_events(), managers=[MANAGER.name], snapshots={t.id: t for t in tasks}
    )
    assert all_ok(checks), [c for c in checks if not c.ok]


def auth(agent: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {demo_token(agent)}"}


@pytest.fixture
def http(db_path: str) -> Iterator[TestClient]:
    app = create_app(Settings(db_path=db_path, tokens=TokenRegistry.demo()), start_background=False)
    with TestClient(app) as client:
        yield client


def done_by_alice(service: DispatchService) -> tuple[int, int]:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    task = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    assert task.completion_event_id is not None
    return task_id, task.completion_event_id


def test_a_retried_reopen_cannot_revoke_a_later_blocked_grant(service: DispatchService) -> None:
    """The reviewer's sequence: reopen completion c, B claims and blocks, the old reopen is
    retried without a key. It names completion c, which the task no longer rests on."""
    task_id, completion = done_by_alice(service)
    service.revise_task(
        MANAGER,
        task_id,
        "Fix it",
        "v1",
        expected_revision=1,
        reopen=True,
        expected_completion=completion,
    )
    b_gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, b_gen, TaskStatus.BLOCKED, message="waiting on input")
    with pytest.raises(CompletionConflict):
        service.revise_task(
            MANAGER,
            task_id,
            "Fix it",
            "v1",
            expected_revision=1,
            reopen=True,
            expected_completion=completion,
        )
    task = service.get_task(task_id)
    assert (task.status, task.lease_owner, task.generation) == (
        TaskStatus.BLOCKED,
        BOB.name,
        b_gen,
    )
    revoked = [e for e in service.get_events(task_id) if e.type is EventType.REVOKED]
    assert [e.data["holder"] for e in revoked] == [ALICE.name]
    replay_ok(service)


def test_reopening_unfinished_work_names_its_generation(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.BLOCKED)
    with pytest.raises(PreconditionRequired) as info:
        service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1, reopen=True)
    assert info.value.extra["field"] == "expected_generation"
    with pytest.raises(Conflict, match="generation") as conflict:
        service.revise_task(
            MANAGER,
            task_id,
            "Fix it",
            "v2",
            expected_revision=1,
            reopen=True,
            expected_generation=gen - 1,
        )
    assert conflict.value.slug == "generation-conflict"
    assert service.get_task(task_id).lease_owner == ALICE.name
    task = service.revise_task(
        MANAGER, task_id, "Fix it", "v2", expected_revision=1, reopen=True, expected_generation=gen
    )
    assert (task.status, task.generation_holder, task.revision) == (TaskStatus.QUEUED, None, 2)
    replay_ok(service)


def test_a_stale_generation_is_rejected_on_a_requeued_task_too(
    service: DispatchService, clock: FakeClock
) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id, ttl_seconds=5).generation
    clock.advance(10)
    service.reap_expired()
    # B claims and releases: the newest grant (and the one a reopen would revoke) is B's.
    b_gen = service.claim(BOB, task_id).generation
    service.release(BOB, task_id, b_gen)
    with pytest.raises(Conflict, match="generation"):
        service.revise_task(
            MANAGER,
            task_id,
            "Fix it",
            "v1",
            expected_revision=1,
            reopen=True,
            expected_generation=gen,
        )
    assert service.get_task(task_id).generation_holder == BOB.name


def accepted_task(service: DispatchService) -> tuple[int, int]:
    task_id, completion = done_by_alice(service)
    service.review(
        MANAGER, task_id, ReviewVerdict.ACCEPTED, reason="ok", expected_completion=completion
    )
    return task_id, completion


def test_force_on_an_accepted_completion_must_name_it(service: DispatchService) -> None:
    task_id, completion = accepted_task(service)
    with pytest.raises(PreconditionRequired):
        service.claim(MANAGER, task_id, force=True)
    with pytest.raises(PreconditionRequired):
        service.force_takeover(MANAGER, task_id, reason="redo", new_owner=BOB.name)
    with pytest.raises(CompletionConflict):
        service.force_takeover(
            MANAGER, task_id, reason="redo", new_owner=BOB.name, expected_completion=completion + 1
        )
    task = service.get_task(task_id)
    assert (task.status, task.review_state) == (TaskStatus.DONE, ReviewVerdict.ACCEPTED)
    task = service.force_takeover(
        MANAGER, task_id, reason="redo", new_owner=BOB.name, expected_completion=completion
    )
    assert (task.status, task.lease_owner, task.completion_event_id) == (
        TaskStatus.RUNNING,
        BOB.name,
        None,
    )
    takeover = next(e for e in service.get_events(task_id) if e.type is EventType.FORCE_TAKEOVER)
    assert takeover.data["displaced_completion"] == {
        "event_id": completion,
        "revision": 1,
        "review_state": "accepted",
        "review_method": "review",
    }
    replay_ok(service)


def test_a_forced_claim_records_the_completion_it_displaces(service: DispatchService) -> None:
    task_id, completion = done_by_alice(service)  # done, not reviewed: no precondition needed
    service.claim(MANAGER, task_id, force=True)
    claimed = [e for e in service.get_events(task_id) if e.type is EventType.CLAIMED][-1]
    assert claimed.data["displaced_completion"]["event_id"] == completion
    assert claimed.data["displaced_completion"]["review_state"] is None
    replay_ok(service)


def test_force_without_the_completion_is_a_428_over_http(http: TestClient) -> None:
    task = http.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()
    tid = task["id"]
    gen = http.post(f"/api/tasks/{tid}/claim", headers=auth("kestrel")).json()["generation"]
    done = http.post(
        f"/api/tasks/{tid}/report",
        json={"type": "status", "generation": gen, "status": "done", "revision": 1},
        headers=auth("kestrel"),
    ).json()
    completion = done["completion_event_id"]
    http.post(
        f"/api/tasks/{tid}/review",
        json={"verdict": "accepted", "reason": "ok", "expected_completion": completion},
        headers=auth("planner"),
    ).raise_for_status()
    res = http.post(f"/api/tasks/{tid}/force", json={"reason": "redo"}, headers=auth("planner"))
    assert res.status_code == 428
    res = http.post(f"/api/tasks/{tid}/claim", json={"force": True}, headers=auth("planner"))
    assert res.status_code == 428
    res = http.post(
        f"/api/tasks/{tid}/force",
        json={"reason": "redo", "expected_completion": completion},
        headers=auth("planner"),
    )
    assert res.status_code == 200, res.text
    assert res.json()["lease"]["owner"] == "planner"


def test_reopen_of_blocked_work_over_http_needs_the_generation(http: TestClient) -> None:
    tid = http.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()["id"]
    gen = http.post(f"/api/tasks/{tid}/claim", headers=auth("kestrel")).json()["generation"]
    http.post(
        f"/api/tasks/{tid}/report",
        json={"type": "status", "generation": gen, "status": "blocked"},
        headers=auth("kestrel"),
    ).raise_for_status()
    body = {"title": "t", "body": "", "reopen": True, "expected_revision": 1}
    res = http.post(f"/api/tasks/{tid}/revisions", json=body, headers=auth("planner"))
    assert res.status_code == 428
    res = http.post(
        f"/api/tasks/{tid}/revisions",
        json={**body, "expected_generation": gen + 5},
        headers=auth("planner"),
    )
    assert res.status_code == 409
    assert res.json()["type"].endswith("generation-conflict")
    res = http.post(
        f"/api/tasks/{tid}/revisions",
        json={**body, "expected_generation": gen},
        headers=auth("planner"),
    )
    assert res.status_code == 201, res.text
    assert res.json()["status"] == "queued"
