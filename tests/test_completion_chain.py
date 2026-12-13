"""The chain from brief to verdict: task -> brief revision + sha256 -> grant generation ->
completion event -> evidence -> review verdict. Nothing may re-attach a link silently."""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from dispatchboard import cli
from dispatchboard.acceptance import TrustedCheck, completion_evidence
from dispatchboard.api import create_app
from dispatchboard.api.schemas import TaskOut
from dispatchboard.auth import TokenRegistry, demo_token
from dispatchboard.clock import FakeClock
from dispatchboard.config import Settings
from dispatchboard.errors import (
    CompletionConflict,
    FenceRejected,
    IdempotencyKeyReused,
    InvalidTransition,
    PreconditionRequired,
    ValidationFailed,
)
from dispatchboard.evals import compute_metrics
from dispatchboard.models import ReviewMethod, ReviewVerdict, TaskStatus, brief_sha256
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants

from .conftest import ALICE, BOB, MANAGER

SHA = "a" * 64
OUT = "b" * 64


def auth(agent: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {demo_token(agent)}"}


def replay_ok(service: DispatchService) -> None:
    tasks, _ = service.list_tasks()
    checks = check_invariants(
        service.repo.iter_events(), managers=[MANAGER.name], snapshots={t.id: t for t in tasks}
    )
    assert all_ok(checks), [c for c in checks if not c.ok]


@pytest.fixture
def http(db_path: str) -> Iterator[TestClient]:
    app = create_app(Settings(db_path=db_path, tokens=TokenRegistry.demo()), start_background=False)
    with TestClient(app) as client:
        yield client


# -- N4: every completion names its revision; acknowledgement fences older requests ----------


def test_done_must_name_its_revision(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    with pytest.raises(ValidationFailed, match="revision"):
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE)
    with pytest.raises(ValidationFailed, match="no brief revision 7"):
        service.report_status(ALICE, task_id, gen, TaskStatus.FAILED, revision=7)
    assert service.get_task(task_id).status is TaskStatus.RUNNING


def test_done_without_a_revision_is_a_validation_error_over_http(http: TestClient) -> None:
    task = http.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()
    claimed = http.post(f"/api/tasks/{task['id']}/claim", headers=auth("kestrel")).json()
    res = http.post(
        f"/api/tasks/{task['id']}/report",
        json={"type": "status", "generation": claimed["generation"], "status": "done"},
        headers=auth("kestrel"),
    )
    assert res.status_code == 422
    assert res.json()["field"] == "revision"


def test_the_cli_requires_the_revision_for_done(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(["done", "1", "--gen", "1", "--url", "http://127.0.0.1:9"])
    assert info.value.code == 2
    assert "--revision" in capsys.readouterr().err


def test_a_request_prepared_before_the_acknowledgement_is_fenced(
    service: DispatchService,
) -> None:
    """The reviewer's delayed request: prepared for revision 1, arrives after the ack of 2."""
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    old = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    new = service.acknowledge(ALICE, task_id, old, 2).generation
    assert new == old + 1
    for late in (
        lambda: service.report_status(ALICE, task_id, old, TaskStatus.DONE, revision=1),
        lambda: service.report_status(ALICE, task_id, old, TaskStatus.DONE, revision=2),
        lambda: service.report_progress(ALICE, task_id, old, percent=90),
        lambda: service.add_artifact(ALICE, task_id, old, name="r", uri="artifact://v1"),
    ):
        with pytest.raises(FenceRejected) as info:
            late()
        assert info.value.extra["reason"] == "stale_generation"
    task = service.get_task(task_id)
    assert (task.status, task.progress, task.lease_owner) == (TaskStatus.RUNNING, None, ALICE.name)
    assert service.report_status(ALICE, task_id, new, TaskStatus.DONE, revision=2).status is (
        TaskStatus.DONE
    )


def test_failing_an_old_revision_records_both_revisions(
    service: DispatchService, clock: FakeClock
) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    service.report_status(ALICE, task_id, gen, TaskStatus.FAILED, revision=1, message="v1 broken")
    status = next(e for e in service.get_events(task_id) if e.data.get("to") == "failed")
    assert (
        status.data["presented_revision"],
        status.data["claimed_revision"],
        status.data["revision"],
    ) == (1, 1, 2)
    other = service.create_task(MANAGER, "Other", "b").id
    g = service.claim(BOB, other).generation
    service.report_status(BOB, other, g, TaskStatus.BLOCKED)  # no revision: recorded as null
    blocked = service.get_events(other)[-1]
    assert blocked.data["presented_revision"] is None
    assert blocked.data["revision"] == 1


# -- N1: a finished task's brief changes only with an explicit reopen --------------------------


def _finish(service: DispatchService, acceptance: str | None = "review", **report: object) -> int:
    task_id = service.create_task(MANAGER, "Ship", "v1", acceptance=acceptance).id
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1, **report)  # type: ignore[arg-type]
    return task_id


def test_a_done_task_records_its_completion(service: DispatchService) -> None:
    task_id = _finish(service)
    task = service.get_task(task_id)
    done = next(e for e in service.get_events(task_id) if e.data.get("to") == "done")
    assert (task.completion_event_id, task.completed_revision) == (done.id, 1)
    assert task.completed_sha256 == done.data["sha256"] == brief_sha256("Ship", "v1")


def test_a_completed_task_cannot_silently_get_a_new_brief(service: DispatchService) -> None:
    """The reviewer's first sequence: done against revision 1, edited, then accepted."""
    task_id = _finish(service)
    with pytest.raises(InvalidTransition, match="reopen"):
        service.revise_task(MANAGER, task_id, "Ship", "v2", expected_revision=1)
    task = service.get_task(task_id)
    assert (task.revision, task.status, task.completed_revision) == (1, TaskStatus.DONE, 1)
    reviewed = service.review(
        MANAGER,
        task_id,
        "accepted",
        reason="looks right",
        expected_completion=task.completion_event_id,
    )
    event = service.get_events(task_id)[-1]
    assert event.data["completion_event_id"] == reviewed.completion_event_id
    assert (event.data["revision"], event.data["sha256"]) == (1, brief_sha256("Ship", "v1"))
    assert event.data["method"] == "review"
    assert reviewed.review_method is ReviewMethod.REVIEW


def test_an_accepted_task_does_not_lend_its_verdict_to_a_new_brief(
    service: DispatchService,
) -> None:
    """The reviewer's second sequence: accepted, then edited, inherits the acceptance."""
    task_id = _finish(service)
    done = service.get_task(task_id)
    accepted = service.review(
        MANAGER, task_id, "accepted", reason="ok", expected_completion=done.completion_event_id
    )
    with pytest.raises(InvalidTransition):
        service.revise_task(MANAGER, task_id, "Ship", "v2", expected_revision=1)
    reopened = service.revise_task(
        MANAGER,
        task_id,
        "Ship",
        "v2",
        expected_revision=1,
        reopen=True,
        expected_completion=accepted.completion_event_id,
    )
    assert (reopened.status, reopened.review_state, reopened.completion_event_id) == (
        TaskStatus.QUEUED,
        None,
        None,
    )
    replay_ok(service)


# -- N5: evidence is bound to the completion ----------------------------------------------------


def test_an_artifact_of_an_older_revision_is_not_evidence(service: DispatchService) -> None:
    """The reviewer's sequence: artifact under revision 1, ack revision 2, done without one."""
    task_id = service.create_task(MANAGER, "Ship", "v1", acceptance="evidence:artifact-sha256").id
    gen = service.claim(ALICE, task_id).generation
    service.add_artifact(ALICE, task_id, gen, name="build", uri="artifact://v1", sha256=SHA)
    service.revise_task(MANAGER, task_id, "Ship", "v2", expected_revision=1)
    gen = service.acknowledge(ALICE, task_id, gen, 2).generation
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=2)
    with pytest.raises(ValidationFailed, match="no artifact"):
        service.review(
            MANAGER,
            task_id,
            "accepted",
            reason="pinned",
            trusted_check=TrustedCheck("unit", SHA, "pytest", 0),
            expected_completion=done.completion_event_id,
        )
    checked = service.run_acceptance_check(
        MANAGER, task_id, reopen=False, expected_completion=done.completion_event_id
    )
    assert checked.evidence_state is ReviewVerdict.REJECTED
    assert service.get_events(task_id)[-1].data["evidence"] == []
    replay_ok(service)


def test_a_failing_summary_is_not_evidence_and_never_verification(
    service: DispatchService,
) -> None:
    """The reviewer's sequence: 'all tests failed' passed the old substring check."""
    task_id = _finish(service, "evidence:summary-mentions-tests", message="all tests failed")
    task = service.get_task(task_id)
    checked = service.run_acceptance_check(
        MANAGER, task_id, reopen=False, expected_completion=task.completion_event_id
    )
    assert checked.evidence_state is ReviewVerdict.REJECTED
    passing = _finish(service, "evidence:summary-mentions-tests", message="tests pass")
    task = service.get_task(passing)
    checked = service.run_acceptance_check(
        MANAGER, passing, expected_completion=task.completion_event_id
    )
    # an observation, not a verdict (ADR-028)
    assert (checked.evidence_state, checked.review_state, checked.review_method) == (
        ReviewVerdict.ACCEPTED,
        None,
        None,
    )
    assert service.get_events(passing)[-1].data["method"] == ReviewMethod.EVIDENCE_CHECK.value
    report = compute_metrics(service.repo.iter_events(), legacy_through=0)
    alice = next(m for m in report.agents if m.agent == ALICE.name)
    assert (alice.reviewed, alice.accepted, alice.evidence_checked, alice.evidence_passed) == (
        0,
        0,
        2,
        1,
    )
    assert report.reviews == {}  # nothing here was verified
    assert TaskOut.build(checked, service.clock.now()).verified is False


def test_an_artifact_after_acceptance_cannot_change_the_verdict(
    service: DispatchService,
) -> None:
    """The reviewer's sequence: a worker appends an artifact after acceptance."""
    task_id = service.create_task(MANAGER, "Ship", "v1", acceptance="trusted:unit").id
    gen = service.claim(ALICE, task_id).generation
    service.add_artifact(ALICE, task_id, gen, name="result", uri="artifact://r", sha256=SHA)
    done = service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    with pytest.raises(ValidationFailed, match="exit"):
        service.review(
            MANAGER,
            task_id,
            "accepted",
            reason="unit tests",
            trusted_check=TrustedCheck("unit", SHA, "python -m unittest", 1),
            expected_completion=done.completion_event_id,
        )
    accepted = service.review(
        MANAGER,
        task_id,
        "accepted",
        reason="unit tests pass on the pinned result",
        trusted_check=TrustedCheck("unit", SHA, "python -m unittest", 0, OUT),
        expected_completion=done.completion_event_id,
    )
    assert accepted.review_method is ReviewMethod.TRUSTED_CHECK
    check = service.get_events(task_id)[-1].data["check"]
    assert check["artifact"]["sha256"] == SHA
    assert check["exit_code"] == 0
    late = service.add_artifact(ALICE, task_id, gen, name="result", uri="artifact://x", sha256=OUT)
    assert (late.review_state, late.review_method) == (
        ReviewVerdict.ACCEPTED,
        ReviewMethod.TRUSTED_CHECK,
    )
    evidence = completion_evidence(late, service.get_events(task_id))
    assert [a.data["uri"] for a in evidence.artifacts] == ["artifact://r"]
    assert [a.data["uri"] for a in evidence.late_artifacts] == ["artifact://x"]
    assert TaskOut.build(late, service.clock.now()).verified is True
    replay_ok(service)


# -- N2: verdicts and reopens name the completion they are about ----------------------------


def test_a_retried_rejection_cannot_revoke_a_later_completion(service: DispatchService) -> None:
    """The reviewer's lost-response sequence: reject (response lost), B finishes, retry."""
    task_id = _finish(service)
    first = service.get_task(task_id).completion_event_id
    service.review(MANAGER, task_id, "rejected", reason="missing tests", expected_completion=first)
    gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, gen, TaskStatus.DONE, revision=1)
    with pytest.raises(CompletionConflict) as info:  # the retry of the lost request
        service.review(
            MANAGER, task_id, "rejected", reason="missing tests", expected_completion=first
        )
    assert info.value.status_code == 409
    task = service.get_task(task_id)
    assert (task.status, task.generation_holder, task.review_state) == (
        TaskStatus.DONE,
        BOB.name,
        None,
    )
    replay_ok(service)


def test_a_retried_reopen_cannot_revoke_a_later_completion(service: DispatchService) -> None:
    task_id = _finish(service)
    first = service.get_task(task_id).completion_event_id
    with pytest.raises(PreconditionRequired):
        service.revise_task(MANAGER, task_id, "Ship", "v1", expected_revision=1, reopen=True)
    service.revise_task(
        MANAGER, task_id, "Ship", "v1", expected_revision=1, reopen=True, expected_completion=first
    )
    gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, gen, TaskStatus.DONE, revision=1)
    with pytest.raises(CompletionConflict):  # same brief, same revision: only the id differs
        service.revise_task(
            MANAGER,
            task_id,
            "Ship",
            "v1",
            expected_revision=1,
            reopen=True,
            expected_completion=first,
        )
    assert service.get_task(task_id).generation_holder == BOB.name
    with pytest.raises(PreconditionRequired):
        service.review(MANAGER, task_id, "accepted", reason="ok", expected_completion=None)
    replay_ok(service)


def test_reopening_a_failed_task_names_its_terminal_report(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Ship", "v1").id
    gen = service.claim(ALICE, task_id).generation
    failed = service.report_status(
        ALICE, task_id, gen, TaskStatus.FAILED, message="no access", revision=1
    )
    assert failed.completion_event_id is not None
    assert failed.completed_revision == 1
    with pytest.raises(CompletionConflict):
        service.revise_task(
            MANAGER,
            task_id,
            "Ship",
            "v2",
            expected_revision=1,
            reopen=True,
            expected_completion=failed.completion_event_id + 1,
        )
    reopened = service.revise_task(
        MANAGER,
        task_id,
        "Ship",
        "v2",
        expected_revision=1,
        reopen=True,
        expected_completion=failed.completion_event_id,
    )
    assert (reopened.status, reopened.completion_event_id) == (TaskStatus.QUEUED, None)
    replay_ok(service)


def test_a_retried_rejection_with_its_key_replays_the_original_outcome(
    service: DispatchService,
) -> None:
    """The lost-response sequence again, this time retried with the same Idempotency-Key."""
    task_id = _finish(service)
    first = service.get_task(task_id).completion_event_id
    original = service.review_idempotent(
        MANAGER,
        task_id,
        "rejected",
        reason="missing tests",
        expected_completion=first,
        idempotency_key="review-1",
    )
    gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, gen, TaskStatus.DONE, revision=1)
    events = len(service.get_events(task_id))
    retried = service.review_idempotent(
        MANAGER,
        task_id,
        "rejected",
        reason="missing tests",
        expected_completion=first,
        idempotency_key="review-1",
    )
    assert retried.replayed
    assert retried.task == original.task  # the outcome of the first request, unchanged
    assert retried.current is not None
    assert (retried.current.status, retried.current.generation_holder) == (
        TaskStatus.DONE,
        BOB.name,
    )
    assert len(service.get_events(task_id)) == events  # nothing happened again
    with pytest.raises(IdempotencyKeyReused):
        service.review(
            MANAGER,
            task_id,
            "accepted",
            reason="other",
            expected_completion=first,
            idempotency_key="review-1",
        )


def test_check_and_reopen_are_idempotent(service: DispatchService) -> None:
    task_id = _finish(service, "evidence:summary-mentions-tests", message="tests pass")
    first = service.get_task(task_id).completion_event_id
    checked = service.run_acceptance_check_idempotent(
        MANAGER, task_id, expected_completion=first, idempotency_key="check-1"
    )
    again = service.run_acceptance_check_idempotent(
        MANAGER, task_id, expected_completion=first, idempotency_key="check-1"
    )
    assert again.replayed
    assert again.task == checked.task
    reopened = service.revise_task_idempotent(
        MANAGER,
        task_id,
        "Ship",
        "v2",
        expected_revision=1,
        reopen=True,
        expected_completion=first,
        idempotency_key="reopen-1",
    )
    replay = service.revise_task_idempotent(
        MANAGER,
        task_id,
        "Ship",
        "v2",
        expected_revision=1,
        reopen=True,
        expected_completion=first,
        idempotency_key="reopen-1",
    )
    assert replay.replayed
    assert replay.task == reopened.task
    assert service.get_task(task_id).revision == 2  # not revised twice
    replay_ok(service)


# -- N7: a replay returns the original outcome, not today's task -------------------------------


def test_a_replayed_takeover_reports_its_own_grant(
    service: DispatchService, clock: FakeClock
) -> None:
    """The reviewer's sequence: key k grants generation 2 to A, key l generation 3 to B."""
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(BOB, task_id)
    k = service.force_takeover(
        MANAGER, task_id, reason="r", new_owner=ALICE.name, idempotency_key="k"
    )
    clock.advance(1)
    service.force_takeover(MANAGER, task_id, reason="r", new_owner=BOB.name, idempotency_key="l")
    retried = service.force_takeover_idempotent(
        MANAGER, task_id, reason="r", new_owner=ALICE.name, idempotency_key="k"
    )
    assert retried.replayed
    assert (retried.task.lease_owner, retried.task.generation) == (ALICE.name, 2)
    assert retried.task.lease_expires_at == k.lease_expires_at
    assert retried.current is not None
    assert (retried.current.lease_owner, retried.current.generation) == (BOB.name, 3)
    assert retried.recorded_at is not None


def test_a_replayed_create_reports_the_original_task(service: DispatchService) -> None:
    created = service.create_task(MANAGER, "old title", "b", idempotency_key="c1")
    service.revise_task(MANAGER, created.id, "new title", "b", expected_revision=1)
    retried = service.create_task_idempotent(MANAGER, "old title", "b", idempotency_key="c1")
    assert (retried.task.title, retried.task.revision) == ("old title", 1)
    assert retried.current is not None
    assert retried.current.title == "new title"


def test_a_retried_acknowledgement_returns_the_new_generation(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "t", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "t", "v2", expected_revision=1)
    acked = service.acknowledge(ALICE, task_id, gen, 2, idempotency_key="ack-1")
    with pytest.raises(FenceRejected):  # without the key the retry carries a stale generation
        service.acknowledge(ALICE, task_id, gen, 2)
    retried = service.acknowledge_idempotent(ALICE, task_id, gen, 2, idempotency_key="ack-1")
    assert retried.replayed
    assert retried.task.generation == acked.generation == gen + 1


def test_replays_over_http_carry_the_original_and_the_current_task(http: TestClient) -> None:
    key = {"Idempotency-Key": "force-k", **auth("planner")}
    task = http.post("/api/tasks", json={"title": "t"}, headers=auth("planner")).json()
    http.post(f"/api/tasks/{task['id']}/claim", headers=auth("owl"))
    body = {"agent": "kestrel", "reason": "rebalance"}
    first = http.post(f"/api/tasks/{task['id']}/force", json=body, headers=key)
    assert first.json()["replay"] is None
    http.post(
        f"/api/tasks/{task['id']}/force",
        json={"agent": "magpie", "reason": "again"},
        headers=auth("planner"),
    )
    again = http.post(f"/api/tasks/{task['id']}/force", json=body, headers=key)
    assert again.headers["idempotent-replayed"] == "true"
    data = again.json()
    assert (data["lease"]["owner"], data["generation"]) == ("kestrel", 2)
    assert (
        data["replay"]["current"]["lease"]["owner"],
        data["replay"]["current"]["generation"],
    ) == (
        "magpie",
        3,
    )


def test_the_cli_reuses_an_idempotency_key_across_invocations(
    http: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from dispatchboard.client import DispatchClient

    monkeypatch.setattr(cli, "_client", lambda args: DispatchClient("", args.token, http=http))
    args = ["create", "--title", "once", "--idempotency-key", "cli-1", "--json"]
    token = ["--token", demo_token("planner")]
    assert cli.main([*args, *token]) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.main([*args, *token]) == 0  # a second process after an unknown outcome
    second = json.loads(capsys.readouterr().out)
    assert second["id"] == first["id"]
    assert second["replay"] is not None
    listed = http.get("/api/tasks", headers=auth("planner")).json()
    assert listed["total"] == 1
