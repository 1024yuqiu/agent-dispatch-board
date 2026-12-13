"""Domain rules added after the independent review: revision-bound grants (H1), reopen after an
expiry requeue (H2), renewals (M1), optimistic revisions (M6), reaper isolation (M4),
idempotency (D1) and verified completion (review / acceptance checks)."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from dispatchboard.clock import FakeClock, to_iso
from dispatchboard.errors import (
    FenceRejected,
    Forbidden,
    IdempotencyKeyReused,
    InvalidTransition,
    RevisionConflict,
    StaleRevision,
    ValidationFailed,
)
from dispatchboard.models import EventType, ReviewVerdict, TaskStatus, brief_sha256
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants

from .conftest import ALICE, BOB, MANAGER


def kinds(service: DispatchService, task_id: int) -> list[str]:
    return [e.type.value for e in service.get_events(task_id)]


def replay_ok(service: DispatchService) -> None:
    tasks, _ = service.list_tasks()
    checks = check_invariants(
        service.repo.iter_events(), managers=[MANAGER.name], snapshots={t.id: t for t in tasks}
    )
    assert all_ok(checks), [c for c in checks if not c.ok]


def _c(service: DispatchService, task_id: int) -> int | None:
    """The completion a task rests on (what a manager reads before judging or reopening it)."""
    return service.get_task(task_id).completion_event_id


# -- H1: a grant is bound to the brief revision it was issued for --------------------------


def test_claim_binds_the_grant_to_the_current_revision(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    task = service.claim(ALICE, task_id)
    assert (task.claimed_revision, task.claimed_sha256) == (1, brief_sha256("Fix it", "v1"))
    claimed = service.get_events(task_id)[1]
    assert claimed.data["revision"] == 1
    assert claimed.data["sha256"] == brief_sha256("Fix it", "v1")


def test_completing_an_old_revision_is_rejected_until_acknowledged(
    service: DispatchService,
) -> None:
    """The reviewer's sequence: claim rev 1, manager revises to rev 2, holder reports done."""
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    revised = service.revise_task(
        MANAGER, task_id, "Fix it", "v2: also add a test", expected_revision=1
    )
    assert revised.needs_ack
    assert service.get_events(task_id)[-1].data["holder_must_ack"] is True

    with pytest.raises(StaleRevision) as info:
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    assert info.value.extra["reason"] == "stale_revision"
    assert info.value.status_code == 409
    with pytest.raises(StaleRevision):  # naming the current revision does not help either
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=2)
    task = service.get_task(task_id)
    assert task.status is TaskStatus.RUNNING
    assert task.lease_owner == ALICE.name  # still the owner: not fenced
    rejected = service.get_events(task_id)[-1]
    assert rejected.type is EventType.FENCE_REJECTED
    assert rejected.data["reason"] == "stale_revision"
    assert rejected.data["claimed_revision"] == 1
    assert rejected.data["current_revision"] == 2

    with pytest.raises(StaleRevision):  # acknowledging a revision that is not current
        service.acknowledge(ALICE, task_id, gen, 1)
    with pytest.raises(FenceRejected):  # only the holder can acknowledge
        service.acknowledge(BOB, task_id, gen, 2)
    acked = service.acknowledge(ALICE, task_id, gen, 2)
    assert (acked.claimed_revision, acked.needs_ack, acked.generation) == (2, False, gen + 1)
    ack = service.get_events(task_id)[-1]
    assert ack.type is EventType.ACKNOWLEDGED
    assert ack.data == {
        "generation": gen + 1,
        "previous_generation": gen,
        "revision": 2,
        "sha256": brief_sha256("Fix it", "v2: also add a test"),
        "previous_revision": 1,
        "expires_at": to_iso(acked.lease_expires_at),  # type: ignore[arg-type]
        "progress_retained": None,
    }
    n = len(service.get_events(task_id))
    service.acknowledge(ALICE, task_id, acked.generation, 2)  # no change, no event
    assert len(service.get_events(task_id)) == n

    # a request prepared before the acknowledgement carries the old generation: fenced
    with pytest.raises(FenceRejected) as fenced:
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=2)
    assert fenced.value.extra["reason"] == "stale_generation"
    with pytest.raises(StaleRevision):  # a stale presented revision is still rejected
        service.report_status(ALICE, task_id, acked.generation, TaskStatus.DONE, revision=1)
    done = service.report_status(ALICE, task_id, acked.generation, TaskStatus.DONE, revision=2)
    assert done.status is TaskStatus.DONE
    status = service.get_events(task_id)[-2].data
    assert (status["revision"], status["presented_revision"]) == (2, 2)
    assert status["sha256"] == brief_sha256("Fix it", "v2: also add a test")
    replay_ok(service)


def test_a_new_grant_binds_the_new_revision(service: DispatchService, clock: FakeClock) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    service.claim(ALICE, task_id, ttl_seconds=5)
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    clock.advance(6)
    task = service.claim(BOB, task_id)
    assert (task.claimed_revision, task.needs_ack) == (2, False)
    service.report_status(BOB, task_id, task.generation, TaskStatus.DONE, revision=2)
    replay_ok(service)


def test_failing_and_blocking_do_not_need_the_new_revision(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    service.report_status(ALICE, task_id, gen, TaskStatus.BLOCKED, message="the brief changed")
    # a failure names the revision the grant is bound to (R17), not the new one
    failed = service.report_status(ALICE, task_id, gen, TaskStatus.FAILED, revision=1)
    assert failed.status is TaskStatus.FAILED


# -- H2: reopen after expiry already requeued the task -------------------------------------


def test_reopen_after_an_expiry_requeue_revokes_the_old_holder(
    service: DispatchService, clock: FakeClock
) -> None:
    """The reviewer's exact sequence: A at 95 %, lease lapses, manager revises with reopen."""
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id, ttl_seconds=10).generation
    service.report_progress(ALICE, task_id, gen, percent=95)
    clock.advance(11)  # expired, not yet observed

    task = service.revise_task(
        MANAGER,
        task_id,
        "Fix it",
        "v2: changed requirements",
        expected_revision=1,
        reopen=True,
        expected_generation=gen,
    )
    assert task.status is TaskStatus.QUEUED
    assert (task.generation_holder, task.progress, task.claimed_revision) == (None, None, None)
    assert kinds(service, task_id)[-4:] == ["lease_expired", "status", "revised", "revoked"]
    revoked = service.get_events(task_id)[-1]
    assert revoked.data == {
        "generation": gen,
        "holder": ALICE.name,
        "reason": "reopen",
        "progress_reset": 95,
    }

    with pytest.raises(FenceRejected) as info:  # A's late artifact is no longer accepted
        service.add_artifact(ALICE, task_id, gen, name="v1result", uri="artifact://v1")
    assert info.value.extra["reason"] == "not_lease_holder"
    nxt = service.claim(BOB, task_id)
    assert (nxt.lease_owner, nxt.generation, nxt.progress) == (BOB.name, gen + 1, None)
    with pytest.raises(FenceRejected) as info:
        service.report_progress(ALICE, task_id, gen, percent=99)
    assert info.value.extra["reason"] == "stale_generation"
    replay_ok(service)


def test_reopen_of_a_requeued_task_with_an_unchanged_brief_is_allowed(
    service: DispatchService, clock: FakeClock
) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    service.claim(ALICE, task_id, ttl_seconds=5)
    clock.advance(6)
    service.reap_expired()
    task = service.revise_task(
        MANAGER,
        task_id,
        "Fix it",
        "v1",
        expected_revision=1,
        reopen=True,
        expected_completion=_c(service, task_id),
        expected_generation=1,
    )
    assert (task.revision, task.generation_holder) == (1, None)
    assert kinds(service, task_id)[-1] == "revoked"
    with pytest.raises(ValidationFailed, match="nothing to do"):  # now there is nothing left
        service.revise_task(
            MANAGER,
            task_id,
            "Fix it",
            "v1",
            expected_revision=1,
            reopen=True,
            expected_completion=_c(service, task_id),
        )


# -- M1, M6 ----------------------------------------------------------------------------------


def test_renew_never_shortens_a_lease(service: DispatchService, clock: FakeClock) -> None:
    task_id = service.create_task(MANAGER, "t", "b").id
    task = service.claim(ALICE, task_id, ttl_seconds=600)
    original = task.lease_expires_at
    clock.advance(1)
    renewed = service.renew(ALICE, task_id, task.generation)  # default ttl is 60 s
    assert renewed.lease_expires_at == original
    assert service.get_events(task_id)[-1].data["extended"] is False
    clock.advance(580)
    extended = service.renew(ALICE, task_id, task.generation, ttl_seconds=60)
    assert extended.lease_expires_at == clock.now() + timedelta(seconds=60)
    replay_ok(service)


def test_a_revision_based_on_a_stale_revision_is_rejected(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Title", "body one").id
    # two managers read revision 1; the first changes the body
    service.revise_task(MANAGER, task_id, "Title", "body two", expected_revision=1)
    # the second changes only the title and resubmits the stale body
    with pytest.raises(RevisionConflict) as info:
        service.revise_task(MANAGER, task_id, "New title", "body one", expected_revision=1)
    assert info.value.status_code == 409
    assert info.value.extra["current_revision"] == 2
    task = service.get_task(task_id)
    assert (task.revision, task.title, task.body) == (2, "Title", "body two")
    assert kinds(service, task_id).count("revised") == 1


# -- M4 -------------------------------------------------------------------------------------


def test_reaper_skips_a_broken_task_and_logs_its_id(
    service: DispatchService,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    app_log: list[logging.LogRecord],
) -> None:
    bad = service.create_task(MANAGER, "bad", "b").id
    good = service.create_task(MANAGER, "good", "b").id
    service.claim(ALICE, bad, ttl_seconds=5)
    clock.advance(1)
    service.claim(BOB, good, ttl_seconds=5)
    clock.advance(10)
    original = DispatchService._observe_expiry

    def flaky(
        self: DispatchService, uow: object, task: object, now: object, observer: str
    ) -> object:
        if getattr(task, "id", None) == bad:
            raise RuntimeError("corrupt row")
        return original(self, uow, task, now, observer)  # type: ignore[arg-type]

    monkeypatch.setattr(DispatchService, "_observe_expiry", flaky)
    assert service.reap_expired() == [good]
    assert service.get_task(good).status is TaskStatus.QUEUED
    assert service.get_task(bad).status is TaskStatus.RUNNING
    record = next(r for r in app_log if "reaper" in r.getMessage())
    assert getattr(record, "task_id", None) == bad


# -- D1 -------------------------------------------------------------------------------------


def test_create_with_an_idempotency_key_happens_once(service: DispatchService) -> None:
    outcome = service.create_task_idempotent(
        MANAGER, "Once", "b", labels=["x"], idempotency_key="req-1"
    )
    retried = service.create_task_idempotent(
        MANAGER, "Once", "b", labels=["x"], idempotency_key="req-1"
    )
    first, again = outcome.task, retried.task
    assert (outcome.replayed, retried.replayed) == (False, True)
    assert again.id == first.id
    assert service.list_tasks()[1] == 1
    assert kinds(service, first.id) == ["created"]
    with pytest.raises(IdempotencyKeyReused):
        service.create_task(MANAGER, "Different", "b", idempotency_key="req-1")
    # keys are per actor and a different key is a different request
    assert service.create_task(MANAGER, "Once", "b", idempotency_key="req-2").id != first.id
    with pytest.raises(ValidationFailed):
        service.create_task(MANAGER, "x", "b", idempotency_key="has spaces")


def test_force_takeover_with_an_idempotency_key_bumps_the_generation_once(
    service: DispatchService,
) -> None:
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(ALICE, task_id)
    first = service.force_takeover(
        MANAGER, task_id, reason="stuck", new_owner=BOB.name, idempotency_key="force-1"
    )
    retried = service.force_takeover_idempotent(
        MANAGER, task_id, reason="stuck", new_owner=BOB.name, idempotency_key="force-1"
    )
    assert retried.replayed
    assert first.generation == retried.task.generation == 2
    assert kinds(service, task_id).count("force_takeover") == 1
    with pytest.raises(IdempotencyKeyReused):
        service.force_takeover(MANAGER, task_id, reason="other", idempotency_key="force-1")
    replay_ok(service)


# -- verified completion -----------------------------------------------------------------------


def _done(service: DispatchService, acceptance: str | None = "review", message: str = "ok") -> int:
    task_id = service.create_task(MANAGER, "Ship", "b", acceptance=acceptance).id
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, message=message, revision=1)
    return task_id


def test_review_accepts_or_rejects_a_reported_done(service: DispatchService) -> None:
    accepted = _done(service)
    assert service.get_task(accepted).review_state is None
    task = service.review(
        MANAGER,
        accepted,
        ReviewVerdict.ACCEPTED,
        reason="tests pass",
        expected_completion=_c(service, accepted),
    )
    assert (task.status, task.review_state) == (TaskStatus.DONE, ReviewVerdict.ACCEPTED)
    review = service.get_events(accepted)[-1]
    assert review.type is EventType.REVIEWED
    assert review.data["done_by"] == ALICE.name
    with pytest.raises(InvalidTransition, match="already reviewed"):
        service.review(
            MANAGER,
            accepted,
            "rejected",
            reason="changed my mind",
            expected_completion=_c(service, accepted),
        )

    rejected = _done(service)
    task = service.review(
        MANAGER,
        rejected,
        "rejected",
        reason="missing tests",
        expected_completion=_c(service, rejected),
    )
    assert (task.status, task.generation_holder, task.review_state) == (
        TaskStatus.QUEUED,
        None,
        None,
    )
    assert kinds(service, rejected)[-3:] == ["reviewed", "revoked", "status"]
    assert service.get_events(rejected)[-1].data["cause"] == "review_rejected"

    kept = _done(service)
    task = service.review(
        MANAGER,
        kept,
        "rejected",
        reason="noted",
        reopen=False,
        expected_completion=_c(service, kept),
    )
    assert (task.status, task.review_state) == (TaskStatus.DONE, ReviewVerdict.REJECTED)

    with pytest.raises(Forbidden):
        service.review(
            ALICE, kept, "accepted", reason="mine", expected_completion=_c(service, kept)
        )
    running = service.create_task(MANAGER, "Not yet", "b").id
    with pytest.raises(InvalidTransition):
        service.review(
            MANAGER,
            running,
            "accepted",
            reason="too early",
            expected_completion=_c(service, running),
        )
    replay_ok(service)


def test_acceptance_checker_is_evaluated_on_the_manager_side(service: DispatchService) -> None:
    passing = _done(service, "checker:summary-mentions-tests", message="all tests pass")
    task = service.run_acceptance_check(MANAGER, passing, expected_completion=_c(service, passing))
    assert task.evidence_state is ReviewVerdict.ACCEPTED

    assert service.get_events(passing)[-1].data["checker"] == "summary-mentions-tests"

    failing = _done(service, "checker:artifact-sha256", message="trust me")
    task = service.run_acceptance_check(MANAGER, failing, expected_completion=_c(service, failing))
    assert task.status is TaskStatus.QUEUED  # rejected and reopened for rework

    plain = _done(service, "review")
    with pytest.raises(ValidationFailed, match="no evidence check"):
        service.run_acceptance_check(MANAGER, plain, expected_completion=_c(service, plain))
    with pytest.raises(ValidationFailed, match="acceptance"):
        service.create_task(MANAGER, "x", "b", acceptance="checker:rm-rf")
    replay_ok(service)
