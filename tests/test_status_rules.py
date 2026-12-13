"""Failures name their grant's revision (R17); acknowledgements say what progress they kept
(R16)."""

from __future__ import annotations

import pytest

from dispatchboard import cli
from dispatchboard.errors import Conflict, ValidationFailed
from dispatchboard.models import EventType, TaskStatus
from dispatchboard.service import DispatchService

from .conftest import ALICE, MANAGER


def test_a_failure_must_present_the_grant_revision(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    with pytest.raises(ValidationFailed, match="revision"):
        service.report_status(ALICE, task_id, gen, TaskStatus.FAILED)
    with pytest.raises(Conflict) as info:  # never tried revision 2: the grant is on 1
        service.report_status(ALICE, task_id, gen, TaskStatus.FAILED, revision=2)
    assert info.value.slug == "stale-revision"
    assert service.get_task(task_id).status is TaskStatus.RUNNING
    failed = service.report_status(ALICE, task_id, gen, TaskStatus.FAILED, revision=1)
    assert (failed.status, failed.completed_revision) == (TaskStatus.FAILED, 1)
    report = [e for e in service.get_events(task_id) if e.data.get("to") == "failed"][-1]
    assert (report.data["presented_revision"], report.data["claimed_revision"]) == (1, 1)


def test_the_cli_requires_the_revision_for_fail(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(["fail", "1", "--gen", "1", "--url", "http://127.0.0.1:9"])
    assert info.value.code == 2
    assert "--revision" in capsys.readouterr().err


def test_an_acknowledgement_records_the_progress_it_keeps(service: DispatchService) -> None:
    task_id = service.create_task(MANAGER, "Fix it", "v1").id
    gen = service.claim(ALICE, task_id).generation
    service.report_progress(ALICE, task_id, gen, percent=40)
    service.revise_task(MANAGER, task_id, "Fix it", "v2", expected_revision=1)
    acked = service.acknowledge(ALICE, task_id, gen, 2)
    assert acked.progress == 40  # carried over (ADR-022)
    ack = next(e for e in service.get_events(task_id) if e.type is EventType.ACKNOWLEDGED)
    assert ack.data["progress_retained"] == 40
