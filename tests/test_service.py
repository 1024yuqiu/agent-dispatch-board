"""Unit tests for the domain service, driven by a fake clock."""

from __future__ import annotations

from datetime import timedelta

import pytest

from dispatchboard.clock import FakeClock
from dispatchboard.errors import (
    ClaimRejected,
    FenceRejected,
    Forbidden,
    InvalidTransition,
    NotFound,
    ValidationFailed,
)
from dispatchboard.models import EventType, ExpiryPolicy, TaskStatus, brief_sha256
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository, SqliteUnitOfWork

from .conftest import ALICE, BOB, MANAGER


def _c(service: DispatchService, task_id: int) -> int | None:
    """The completion a task rests on (what a manager reads before judging or reopening it)."""
    return service.get_task(task_id).completion_event_id


def types(service: DispatchService, task_id: int) -> list[str]:
    return [e.type.value for e in service.get_events(task_id)]


def new_task(service: DispatchService, title: str = "Fix the build") -> int:
    return service.create_task(MANAGER, title, "Steps:\r\n1. run it\r\n").id


# -- briefs --------------------------------------------------------------------------------


def test_create_writes_revision_one_and_created_event(service: DispatchService) -> None:
    task = service.create_task(
        MANAGER, "Fix the build", "line 1\r\nline 2", priority=2, labels=["CI", "ci", "urgent"]
    )
    assert task.status is TaskStatus.QUEUED
    assert task.revision == 1
    assert task.labels == ("ci", "urgent")
    assert task.body == "line 1\nline 2"
    [rev] = service.get_revisions(task.id)
    assert rev.revision == 1
    assert rev.created_by == "planner"
    assert rev.sha256 == brief_sha256("Fix the build", "line 1\nline 2")
    # CRLF and LF produce the same hash
    assert rev.sha256 == brief_sha256("Fix the build", "line 1\r\nline 2")
    [ev] = service.get_events(task.id)
    assert ev.type is EventType.CREATED
    assert ev.data["sha256"] == rev.sha256


def test_create_is_fail_closed_when_revision_cannot_be_written(
    service: DispatchService, repo: SqliteRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: SqliteUnitOfWork, revision: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(SqliteUnitOfWork, "insert_revision", boom)
    with pytest.raises(RuntimeError):
        service.create_task(MANAGER, "Doomed", "body")
    assert repo.counts_by_status()[TaskStatus.QUEUED] == 0
    assert repo.max_event_id() == 0


def test_workers_cannot_manage(service: DispatchService) -> None:
    with pytest.raises(Forbidden):
        service.create_task(ALICE, "x", "y")
    task_id = new_task(service)
    with pytest.raises(Forbidden):
        service.revise_task(ALICE, task_id, "x", "y", expected_revision=1)
    with pytest.raises(Forbidden):
        service.force_takeover(ALICE, task_id, reason="mine now")
    with pytest.raises(Forbidden):
        service.claim(ALICE, task_id, force=True)


@pytest.mark.parametrize(
    ("title", "body", "kwargs"),
    [
        ("", "b", {}),
        ("two\nlines", "b", {}),
        ("x" * 201, "b", {}),
        ("ok", "x" * 50_001, {}),
        ("ok", "b", {"labels": ["Not A Label!"]}),
        ("ok", "b", {"labels": [f"l{i}" for i in range(13)]}),
        ("ok", "b", {"priority": 5000}),
    ],
)
def test_create_validation(
    service: DispatchService, title: str, body: str, kwargs: dict[str, object]
) -> None:
    with pytest.raises(ValidationFailed):
        service.create_task(MANAGER, title, body, **kwargs)  # type: ignore[arg-type]


def test_revise_appends_and_keeps_old_revisions(service: DispatchService) -> None:
    task_id = new_task(service)
    before = service.get_revisions(task_id)[0]
    task = service.revise_task(
        MANAGER, task_id, "Fix the build", "Steps:\n1. run it\n2. fix it\n", expected_revision=1
    )
    assert task.revision == 2
    revs = service.get_revisions(task_id)
    assert [r.revision for r in revs] == [1, 2]
    assert revs[0] == before
    assert revs[1].sha256 != revs[0].sha256
    revised = service.get_events(task_id)[-1]
    assert revised.type is EventType.REVISED
    assert revised.data["previous_revision"] == 1


def test_revise_unchanged_brief_is_rejected(service: DispatchService) -> None:
    task_id = new_task(service)
    with pytest.raises(ValidationFailed):
        service.revise_task(
            MANAGER, task_id, "Fix the build", "Steps:\n1. run it\n", expected_revision=1
        )


def test_reopen_done_task(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    task = service.revise_task(
        MANAGER,
        task_id,
        "Fix the build",
        "Also add a test",
        expected_revision=1,
        reopen=True,
        expected_completion=_c(service, task_id),
    )
    assert task.status is TaskStatus.QUEUED
    assert task.progress is None
    last = service.get_events(task_id)[-1]
    assert last.data == {"from": "done", "to": "queued", "cause": "reopen"}
    # reopening with the same text is allowed and does not create a revision
    gen = service.claim(BOB, task_id).generation
    bound = service.get_task(task_id).claimed_revision
    service.report_status(BOB, task_id, gen, TaskStatus.FAILED, revision=bound)
    task = service.revise_task(
        MANAGER,
        task_id,
        task.title,
        task.body,
        expected_revision=task.revision,
        reopen=True,
        expected_completion=_c(service, task_id),
    )
    assert task.revision == 2
    assert task.status is TaskStatus.QUEUED


def test_reopen_blocked_task_releases_its_lease(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.BLOCKED, message="which branch?")
    task = service.revise_task(
        MANAGER,
        task_id,
        "Fix the build",
        "Use main.",
        expected_revision=1,
        reopen=True,
        expected_completion=_c(service, task_id),
        expected_generation=gen,
    )
    assert task.status is TaskStatus.QUEUED
    assert task.lease_owner is None
    assert task.generation_holder is None
    assert types(service, task_id)[-3:] == ["released", "revoked", "status"]
    # the evicted holder's token is dead for every kind of write
    for call, reason in (
        (
            lambda: service.add_artifact(ALICE, task_id, gen, name="x", uri="artifact://x"),
            "not_lease_holder",
        ),
        (lambda: service.add_note(ALICE, task_id, gen, "still mine?"), "not_lease_holder"),
        (lambda: service.report_progress(ALICE, task_id, gen, percent=90), "no_lease"),
        (
            lambda: service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1),
            "no_lease",
        ),
    ):
        with pytest.raises(FenceRejected) as info:
            call()
        assert info.value.extra["reason"] == reason
    # the next claimant starts clean
    task = service.claim(BOB, task_id)
    assert (task.generation, task.progress) == (gen + 1, None)


def test_reopen_needs_something_to_do(service: DispatchService) -> None:
    task_id = new_task(service)
    task = service.get_task(task_id)
    with pytest.raises(ValidationFailed):
        service.revise_task(
            MANAGER,
            task_id,
            task.title,
            task.body,
            expected_revision=1,
            reopen=True,
            expected_completion=_c(service, task_id),
        )
    assert types(service, task_id) == ["created"]


def test_reopen_running_task_is_invalid(service: DispatchService) -> None:
    task_id = new_task(service)
    service.claim(ALICE, task_id)
    with pytest.raises(InvalidTransition):
        service.revise_task(
            MANAGER,
            task_id,
            "Fix the build",
            "changed",
            expected_revision=1,
            reopen=True,
            expected_completion=_c(service, task_id),
        )
    # revising without reopen is fine while someone works on it
    revised = service.revise_task(MANAGER, task_id, "Fix the build", "changed", expected_revision=1)
    assert revised.revision == 2


# -- claims --------------------------------------------------------------------------------


def test_claim_bumps_generation_and_starts_lease(
    service: DispatchService, clock: FakeClock
) -> None:
    task_id = new_task(service)
    task = service.claim(ALICE, task_id, ttl_seconds=30)
    assert task.status is TaskStatus.RUNNING
    assert task.generation == 1
    assert task.lease_owner == "worker-a"
    assert task.generation_holder == "worker-a"
    assert task.lease_expires_at is not None
    assert (task.lease_expires_at - clock.now()).total_seconds() == 30
    assert types(service, task_id) == ["created", "claimed", "status"]


def test_second_claim_is_rejected_and_recorded(service: DispatchService) -> None:
    task_id = new_task(service)
    service.claim(ALICE, task_id)
    with pytest.raises(ClaimRejected) as info:
        service.claim(BOB, task_id)
    assert info.value.extra["reason"] == "held_by_other"
    assert info.value.extra["holder"] == "worker-a"
    with pytest.raises(ClaimRejected) as info:
        service.claim(ALICE, task_id)
    assert info.value.extra["reason"] == "held_by_you"
    rejected = [e for e in service.get_events(task_id) if e.type is EventType.CLAIM_REJECTED]
    assert [e.actor for e in rejected] == ["worker-b", "worker-a"]
    assert service.get_task(task_id).generation == 1


def test_claim_after_expiry_records_expiry_once(service: DispatchService, clock: FakeClock) -> None:
    task_id = new_task(service)
    service.claim(ALICE, task_id, ttl_seconds=10)
    clock.advance(10)  # expiry is inclusive: expires_at <= now means expired
    task = service.claim(BOB, task_id, ttl_seconds=10)
    assert task.generation == 2
    assert task.lease_owner == "worker-b"
    evs = service.get_events(task_id)
    expired = [e for e in evs if e.type is EventType.LEASE_EXPIRED]
    assert len(expired) == 1
    assert expired[0].data["holder"] == "worker-a"
    assert expired[0].data["generation"] == 1
    assert expired[0].data["observed_by"] == "worker-b"
    # the policy requeued the task before the new claim
    statuses = [(e.data["from"], e.data["to"]) for e in evs if e.type is EventType.STATUS]
    assert statuses == [("queued", "running"), ("running", "queued"), ("queued", "running")]


def test_terminal_tasks_need_force(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    with pytest.raises(ClaimRejected) as info:
        service.claim(BOB, task_id)
    assert info.value.extra["reason"] == "terminal_status"
    task = service.claim(MANAGER, task_id, force=True)
    assert task.status is TaskStatus.RUNNING
    assert task.generation == 2
    assert task.progress is None


def test_claim_validates_ttl(service: DispatchService) -> None:
    task_id = new_task(service)
    for bad in (0.5, 3601):
        with pytest.raises(ValidationFailed):
            service.claim(ALICE, task_id, ttl_seconds=bad)


def test_unknown_task(service: DispatchService) -> None:
    for call in (
        lambda: service.claim(ALICE, 999),
        lambda: service.get_task(999),
        lambda: service.get_events(999),
        lambda: service.get_revisions(999),
    ):
        with pytest.raises(NotFound):
            call()


# -- renew ---------------------------------------------------------------------------------


def test_renew_extends_lease(service: DispatchService, clock: FakeClock) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id, ttl_seconds=10).generation
    clock.advance(8)
    task = service.renew(ALICE, task_id, gen, ttl_seconds=10)
    assert task.lease_expires_at == clock.now() + timedelta(seconds=10)
    assert task.lease_live(clock.advance(9))
    assert types(service, task_id)[-1] == "renewed"


@pytest.mark.parametrize(
    ("who", "gen", "reason"),
    [
        (ALICE, None, "missing_generation"),
        (ALICE, 0, "stale_generation"),
        (ALICE, 7, "stale_generation"),
        (BOB, 1, "not_lease_holder"),
    ],
)
def test_renew_is_fenced(
    service: DispatchService, who: object, gen: int | None, reason: str
) -> None:
    task_id = new_task(service)
    service.claim(ALICE, task_id)
    with pytest.raises(FenceRejected) as info:
        service.renew(who, task_id, gen)  # type: ignore[arg-type]
    assert info.value.extra["reason"] == reason
    last = service.get_events(task_id)[-1]
    assert last.type is EventType.FENCE_REJECTED
    assert last.data["op"] == "renew"


def test_renew_after_expiry_is_fenced(service: DispatchService, clock: FakeClock) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id, ttl_seconds=5).generation
    clock.advance(6)
    with pytest.raises(FenceRejected) as info:
        service.renew(ALICE, task_id, gen)
    assert info.value.extra["reason"] == "lease_expired"
    with pytest.raises(FenceRejected) as info:
        service.renew(BOB, task_id, None)
    assert info.value.extra["reason"] == "no_lease"
    assert types(service, task_id).count("lease_expired") == 1


# -- fencing of reports --------------------------------------------------------------------


def test_stale_write_changes_nothing_but_the_log(
    service: DispatchService, clock: FakeClock
) -> None:
    task_id = new_task(service)
    old_gen = service.claim(ALICE, task_id, ttl_seconds=5).generation
    clock.advance(6)
    new_gen = service.claim(BOB, task_id, ttl_seconds=60).generation
    assert new_gen == old_gen + 1
    before = service.get_task(task_id)
    n_events = len(service.get_events(task_id))
    for call in (
        lambda: service.report_status(ALICE, task_id, old_gen, TaskStatus.DONE, revision=1),
        lambda: service.report_progress(ALICE, task_id, old_gen, percent=99),
        lambda: service.add_note(ALICE, task_id, old_gen, "I am still here"),
        lambda: service.add_artifact(ALICE, task_id, old_gen, name="x", uri="file://x"),
        lambda: service.release(ALICE, task_id, old_gen),
    ):
        with pytest.raises(FenceRejected) as info:
            call()
        assert info.value.extra["reason"] == "stale_generation"
        assert service.get_task(task_id) == before
        events = service.get_events(task_id)
        assert len(events) == n_events + 1
        assert events[-1].type is EventType.FENCE_REJECTED
        assert events[-1].data["presented_generation"] == old_gen
        assert events[-1].data["current_generation"] == new_gen
        n_events += 1


def test_live_lease_requires_generation_for_every_write(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    with pytest.raises(FenceRejected):
        service.report_progress(ALICE, task_id, None, percent=10)
    with pytest.raises(FenceRejected):
        service.add_note(BOB, task_id, gen, "not mine")
    with pytest.raises(FenceRejected):
        service.add_note(ALICE, task_id, None, "forgot my token")
    # managers may comment without a token
    service.add_note(MANAGER, task_id, None, "please prioritise")
    task = service.report_progress(ALICE, task_id, gen, percent=40, message="tests pass")
    assert task.progress == 40
    task = service.add_artifact(
        ALICE, task_id, gen, name="report", uri="artifact://1", sha256="a" * 64
    )
    assert types(service, task_id)[-1] == "artifact"


def test_writes_without_a_lease(service: DispatchService, clock: FakeClock) -> None:
    task_id = new_task(service)
    # no lease at all: anyone may comment; progress, artifacts and status changes are fenced
    service.add_note(ALICE, task_id, None, "looks like a dupe")
    with pytest.raises(FenceRejected) as info:
        service.report_status(ALICE, task_id, None, TaskStatus.DONE, revision=1)
    assert info.value.extra["reason"] == "no_lease"
    with pytest.raises(FenceRejected) as info:
        service.report_progress(ALICE, task_id, None, percent=3)
    assert info.value.extra["reason"] == "no_lease"
    with pytest.raises(FenceRejected) as info:
        service.add_artifact(ALICE, task_id, None, name="x", uri="artifact://x")
    assert info.value.extra["reason"] == "missing_generation"
    gen = service.claim(ALICE, task_id, ttl_seconds=5).generation
    clock.advance(5)
    # expired lease: the former holder may still log a note with its (still newest) generation
    service.add_note(ALICE, task_id, gen, "sorry, I was paused")
    with pytest.raises(FenceRejected) as info:
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    assert info.value.extra["reason"] == "lease_expired"
    with pytest.raises(FenceRejected):
        service.add_note(ALICE, task_id, gen - 1, "ancient")
    # a late artifact from the holder of the newest generation is kept; nobody else may add one
    service.add_artifact(ALICE, task_id, gen, name="late.log", uri="artifact://late")
    with pytest.raises(FenceRejected) as info:
        service.add_artifact(BOB, task_id, gen, name="x", uri="artifact://x")
    assert info.value.extra["reason"] == "not_lease_holder"
    with pytest.raises(FenceRejected) as info:
        service.add_note(BOB, task_id, gen, "pretending")
    assert info.value.extra["reason"] == "not_lease_holder"
    with pytest.raises(FenceRejected):
        service.report_progress(ALICE, task_id, gen, percent=90)


def test_finished_task_rejects_progress_from_anyone(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    for who, presented in ((BOB, None), (ALICE, gen), (ALICE, None)):
        with pytest.raises(FenceRejected):
            service.report_progress(who, task_id, presented, percent=3)
    assert service.get_task(task_id).progress == 100
    # the finishing agent may still attach an artifact with its generation
    service.add_artifact(ALICE, task_id, gen, name="report", uri="artifact://report")


def test_status_transitions(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    with pytest.raises(ValidationFailed):
        service.report_status(ALICE, task_id, gen, TaskStatus.QUEUED)
    with pytest.raises(InvalidTransition):
        service.report_status(ALICE, task_id, gen, TaskStatus.RUNNING)
    task = service.report_status(ALICE, task_id, gen, TaskStatus.BLOCKED, message="need input")
    assert task.status is TaskStatus.BLOCKED
    assert task.lease_owner == "worker-a"  # blocked keeps the lease
    task = service.report_status(ALICE, task_id, gen, TaskStatus.RUNNING)
    task = service.report_status(
        ALICE, task_id, gen, TaskStatus.DONE, message="shipped", revision=1
    )
    assert task.status is TaskStatus.DONE
    assert task.lease_owner is None
    assert task.progress == 100
    evs = service.get_events(task_id)
    assert [e.type.value for e in evs[-2:]] == ["status", "released"]
    assert evs[-2].data["message"] == "shipped"
    assert evs[-1].data == {"generation": gen, "reason": "done"}


def test_release(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    task = service.release(ALICE, task_id, gen, reason="out of time")
    assert task.status is TaskStatus.QUEUED
    assert task.lease_owner is None
    gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, gen, TaskStatus.BLOCKED)
    task = service.release(BOB, task_id, gen)
    assert task.status is TaskStatus.BLOCKED
    assert task.lease_owner is None
    # a blocked task without a lease can be claimed again
    assert service.claim(ALICE, task_id).generation == 3


# -- force takeover ------------------------------------------------------------------------


def test_force_takeover_evicts_and_fences(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    task = service.force_takeover(MANAGER, task_id, reason="stuck for hours", new_owner="worker-b")
    assert task.generation == gen + 1
    assert task.lease_owner == "worker-b"
    ev = service.get_events(task_id)[-1]
    assert ev.type is EventType.FORCE_TAKEOVER
    assert ev.data["evicted"] == "worker-a"
    assert ev.data["evicted_generation"] == gen
    assert ev.data["reason"] == "stuck for hours"
    with pytest.raises(FenceRejected):
        service.report_status(ALICE, task_id, gen, TaskStatus.DONE, revision=1)
    service.report_status(BOB, task_id, task.generation, TaskStatus.DONE, revision=1)


def test_force_takeover_of_idle_and_finished_tasks(service: DispatchService) -> None:
    task_id = new_task(service)
    task = service.force_takeover(MANAGER, task_id, reason="I will do it")
    assert task.lease_owner == "planner"
    assert service.get_events(task_id)[-2].data["evicted"] is None
    service.report_status(MANAGER, task_id, task.generation, TaskStatus.DONE, revision=1)
    task = service.force_takeover(MANAGER, task_id, reason="redo", new_owner="worker-a")
    assert task.status is TaskStatus.RUNNING
    assert task.progress is None
    assert service.get_events(task_id)[-1].data["cause"] == "force_takeover"


def test_force_takeover_validation(service: DispatchService) -> None:
    task_id = new_task(service)
    with pytest.raises(ValidationFailed):
        service.force_takeover(MANAGER, task_id, reason="   ")
    with pytest.raises(ValidationFailed):
        service.force_takeover(MANAGER, task_id, reason="x", new_owner="Bad Name")
    with pytest.raises(ValidationFailed):
        service.force_takeover(MANAGER, task_id, reason="x", new_owner="system")


# -- expiry and the reaper -----------------------------------------------------------------


def test_reaper_requeues_exactly_once(service: DispatchService, clock: FakeClock) -> None:
    a, b = new_task(service, "a"), new_task(service, "b")
    service.claim(ALICE, a, ttl_seconds=5)
    service.claim(BOB, b, ttl_seconds=50)
    assert service.reap_expired() == []
    clock.advance(6)
    assert service.reap_expired() == [a]
    assert service.reap_expired() == []
    assert service.get_task(a).status is TaskStatus.QUEUED
    assert service.get_task(b).status is TaskStatus.RUNNING
    expired = [e for e in service.get_events(a) if e.type is EventType.LEASE_EXPIRED]
    assert len(expired) == 1
    assert expired[0].data["observed_by"] == "reaper"
    assert expired[0].actor == "system"


def test_block_policy(repo: SqliteRepository, clock: FakeClock) -> None:
    service = DispatchService(repo, clock, expiry_policy=ExpiryPolicy.BLOCK, default_ttl=10)
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(ALICE, task_id)
    clock.advance(11)
    service.reap_expired()
    task = service.get_task(task_id)
    assert task.status is TaskStatus.BLOCKED
    assert task.lease_owner is None
    # an already blocked task whose lease lapses stays blocked
    gen = service.claim(BOB, task_id).generation
    service.report_status(BOB, task_id, gen, TaskStatus.BLOCKED)
    clock.advance(11)
    service.reap_expired()
    assert service.get_task(task_id).status is TaskStatus.BLOCKED
    assert types(service, task_id).count("lease_expired") == 2


def test_service_rejects_bad_ttl_configuration(repo: SqliteRepository) -> None:
    with pytest.raises(ValueError, match="default_ttl"):
        DispatchService(repo, default_ttl=0.1, min_ttl=1)


def test_list_tasks_passthrough(service: DispatchService) -> None:
    new_task(service, "one")
    new_task(service, "two")
    tasks, total = service.list_tasks()
    assert total == 2
    assert {t.title for t in tasks} == {"one", "two"}


def test_message_and_artifact_validation(service: DispatchService) -> None:
    task_id = new_task(service)
    gen = service.claim(ALICE, task_id).generation
    with pytest.raises(ValidationFailed):
        service.report_progress(ALICE, task_id, gen, percent=101)
    with pytest.raises(ValidationFailed):
        service.report_progress(ALICE, task_id, gen, message="x" * 4001)
    with pytest.raises(ValidationFailed):
        service.add_note(ALICE, task_id, gen, "  ")
    with pytest.raises(ValidationFailed):
        service.add_artifact(ALICE, task_id, gen, name="", uri="x")
    with pytest.raises(ValidationFailed):
        service.add_artifact(ALICE, task_id, gen, name="x", uri="")
    with pytest.raises(ValidationFailed):
        service.add_artifact(ALICE, task_id, gen, name="x", uri="y", sha256="XYZ")
