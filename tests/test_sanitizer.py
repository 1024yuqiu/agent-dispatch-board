"""The publication sanitizer is an allowlist (R7): every event type the board writes, nested
fields included, is aliased or reduced; anything it does not know stops the export."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dispatchboard.acceptance import TrustedCheck
from dispatchboard.clock import FakeClock
from dispatchboard.errors import ClaimRejected, FenceRejected
from dispatchboard.models import EventType, ReviewVerdict, TaskStatus
from dispatchboard.service import DispatchService

from .conftest import ALICE, BOB, MANAGER

ROOT = Path(__file__).resolve().parents[1]
SHA = "f" * 64


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _api(events: list[Any]) -> list[dict[str, Any]]:
    """Events in the shape the API returns them."""
    return [
        {
            "id": e.id,
            "task_id": e.task_id,
            "ts": e.ts.isoformat().replace("+00:00", "Z"),
            "actor": e.actor,
            "type": e.type.value,
            "data": e.data,
        }
        for e in events
    ]


def _every_event_type(service: DispatchService, clock: FakeClock) -> list[dict[str, Any]]:
    # 1: revision under a lease, acknowledgement, progress, renewal, note, artifact, done,
    #    an evidence observation, a trusted check, then a forced claim displacing the verdict
    t1 = service.create_task(
        MANAGER, "Rename the payroll export", "v1", labels=["team-x"], acceptance="trusted:unit"
    ).id
    gen = service.claim(ALICE, t1, ttl_seconds=60).generation
    service.revise_task(MANAGER, t1, "Rename the payroll export", "v2", expected_revision=1)
    gen = service.acknowledge(ALICE, t1, gen, 2).generation
    service.report_progress(ALICE, t1, gen, percent=50, message="halfway, see /home/alice/x")
    service.renew(ALICE, t1, gen, ttl_seconds=120)
    service.add_note(ALICE, t1, gen, "call me at the office")
    service.add_artifact(ALICE, t1, gen, name="export.py", uri="file:/home/alice/e.py", sha256=SHA)
    with pytest.raises(FenceRejected):  # a write without the lease: fence_rejected
        service.report_progress(BOB, t1, gen, percent=1)
    done = service.report_status(ALICE, t1, gen, TaskStatus.DONE, revision=2, message="ok")
    service.review(
        MANAGER,
        t1,
        ReviewVerdict.ACCEPTED,
        reason="suite passed on host build-7",
        expected_completion=done.completion_event_id,
        trusted_check=TrustedCheck("unit", SHA, "pytest -q /srv/checks", 0, SHA, SHA),
    )
    service.claim(MANAGER, t1, force=True, expected_completion=done.completion_event_id)
    # 2: an expiry observed by another worker, a claim rejection, a takeover, a release
    t2 = service.create_task(MANAGER, "Second", "v1", acceptance="evidence:artifact-sha256").id
    service.claim(ALICE, t2, ttl_seconds=5)
    clock.advance(10)
    gen = service.claim(BOB, t2, ttl_seconds=60).generation
    with pytest.raises(ClaimRejected):
        service.claim(ALICE, t2)
    taken = service.force_takeover(MANAGER, t2, reason="Bob is on leave", new_owner=ALICE.name)
    service.release(ALICE, t2, taken.generation, reason="handing back")
    # 3: done, a failed evidence check (reopen: revoked), then a manager override
    t3 = service.create_task(MANAGER, "Third", "v1", acceptance="evidence:artifact-sha256").id
    gen = service.claim(BOB, t3).generation
    done = service.report_status(BOB, t3, gen, TaskStatus.DONE, revision=1)
    service.run_acceptance_check(MANAGER, t3, expected_completion=done.completion_event_id)
    t4 = service.create_task(MANAGER, "Fourth", "v1", acceptance="trusted:unit").id
    gen = service.claim(BOB, t4).generation
    done = service.report_status(BOB, t4, gen, TaskStatus.DONE, revision=1)
    service.review(
        MANAGER, t4, "accepted", reason="by hand", expected_completion=done.completion_event_id
    )
    return _api(service.repo.get_events())


def test_every_event_type_is_published_without_identities(
    service: DispatchService, clock: FakeClock
) -> None:
    sanitizer = _load("sanitize_trace")
    events = _every_event_type(service, clock)
    seen = {e["type"] for e in events}
    assert seen == {t.value for t in EventType}, {t.value for t in EventType} - seen
    trace = sanitizer.sanitize(events, managers=[MANAGER.name])
    text = json.dumps(trace)
    for secret in (ALICE.name, BOB.name, "/home", "/srv", "build-7", "payroll", "team-x", "leave"):
        assert secret not in text, secret
    assert "2025-" not in text  # every timestamp, nested deadlines included, is relative
    assert SHA not in text
    assert SHA[:12] in text
    assert '"unit"' not in text
    assert "check-1" in text
    by_type = {r["type"]: r for r in trace}
    assert by_type["lease_expired"]["data"]["holder"] == "Agent A"
    assert by_type["lease_expired"]["data"]["observed_by"] == "Agent B"
    assert isinstance(by_type["lease_expired"]["data"]["expired_at"], float)
    assert isinstance(by_type["claimed"]["data"]["expires_at"], float)
    assert by_type["force_takeover"]["data"]["evicted"] == "Agent B"
    assert by_type["created"]["data"]["acceptance"] in {"trusted", "evidence"}
    assert by_type["created"]["data"]["labels"] in {0, 1}


def test_an_unknown_field_or_type_stops_the_export() -> None:
    sanitizer = _load("sanitize_trace")
    base = {"id": 1, "task_id": 1, "ts": "2025-01-01T00:00:00Z", "actor": "x"}
    with pytest.raises(sanitizer.UnknownField, match="secret_ip"):
        sanitizer.sanitize(
            [{**base, "type": "note", "data": {"text": "hi", "secret_ip": "10.0.0.1"}}],
            managers=[],
        )
    with pytest.raises(sanitizer.UnknownField, match="where"):
        sanitizer.sanitize(
            [
                {
                    **base,
                    "type": "reviewed",
                    "data": {"verdict": "accepted", "check": {"name": "u", "where": "host-1"}},
                }
            ],
            managers=[],
        )
    with pytest.raises(sanitizer.UnknownField, match="telemetry"):
        sanitizer.sanitize([{**base, "type": "telemetry", "data": {}}], managers=[])


def test_metrics_share_the_trace_aliases_and_drop_details() -> None:
    sanitizer = _load("sanitize_trace")
    s = sanitizer.Sanitizer(managers=["manager"])
    s.events(
        [
            {
                "id": 1,
                "task_id": 1,
                "ts": "2025-01-01T00:00:00Z",
                "actor": "worker-2",
                "type": "note",
                "data": {"text": "x"},
            }
        ]
    )
    clean = s.metrics(
        {
            "outcome": "complete",
            "postconditions": {"takeover_evicted_a_worker": {"ok": True, "detail": "worker-1"}},
            "errors": [{"kind": "takeover", "task": 2, "error": "x", "detail": "worker-1 at /x"}],
            "tool_calls": {"worker-1": 3, "worker-2": 4},
            "recovered_from_failed_tool_call": ["worker-1"],
            "interventions": [{"t": 1.0, "kind": "takeover", "task": 2, "evicted": "worker-1"}],
            "suite_sha256": SHA,
        }
    )
    text = json.dumps(clean)
    assert "worker-" not in text
    assert "/x" not in text
    assert clean["tool_calls"] == {"Agent B": 3, "Agent A": 4}  # worker-2 appeared first
    assert clean["postconditions"] == {"takeover_evicted_a_worker": True}
    with pytest.raises(sanitizer.UnknownField):
        s.metrics({"hostname": "box-1"})
