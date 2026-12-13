"""Upgrading a first-schema database with live grants (N3).

The first schema let a manager revise a brief while a worker held the task, and its claim events
name no revision. The upgrade must reconstruct each grant's revision from the event order (or
demand a fresh acknowledgement where it cannot), must never rewrite a stored event, and the
replay checker must read the old events with the old rules.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from dispatchboard.clock import FakeClock, to_iso
from dispatchboard.errors import StaleRevision
from dispatchboard.models import EventFormats, TaskStatus, brief_sha256
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import check_invariants
from dispatchboard.storage.sqlite import SqliteRepository, load_migrations

from .conftest import ALICE, BOB, MANAGER

SHA1 = brief_sha256("Fix it", "v1")
SHA2 = brief_sha256("Fix it", "v2")


def _v1_database(path: Path, clock: FakeClock) -> None:
    """Three running tasks written the way the first release wrote them."""
    repo = SqliteRepository(path, migrate=False)
    repo.migrate(target=1)
    conn = repo.raw_connection()
    now = clock.now()
    stamp = to_iso(now)
    expires = to_iso(now + timedelta(seconds=600))

    def event(task_id: int, actor: str, kind: str, data: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO events (task_id, ts, actor, type, data) VALUES (?, ?, ?, ?, ?)",
            (task_id, stamp, actor, kind, json.dumps(data)),
        )

    created = {"revision": 1, "sha256": SHA1, "title": "Fix it", "priority": 0, "labels": []}
    claim = {
        "generation": 1,
        "ttl_seconds": 600.0,
        "expires_at": expires,
        "from_status": "queued",
        "forced": False,
    }
    running = {"from": "queued", "to": "running", "cause": "claim", "generation": 1}
    revised = {"revision": 2, "previous_revision": 1, "sha256": SHA2, "title": "Fix it"}
    conn.execute("BEGIN IMMEDIATE")
    for task_id, owner in ((1, ALICE.name), (2, ALICE.name), (3, BOB.name)):
        conn.execute(
            "INSERT INTO tasks (status, created_by, created_at, updated_at, current_revision,"
            " generation, lease_owner, lease_expires_at, generation_holder)"
            " VALUES ('running', 'planner', ?, ?, 2, 1, ?, ?, ?)",
            (stamp, stamp, owner, expires, owner),
        )
        conn.execute(
            "INSERT INTO brief_revisions VALUES (?, 1, 'Fix it', 'v1', ?, 'planner', ?)",
            (task_id, SHA1, stamp),
        )
        conn.execute(
            "INSERT INTO brief_revisions VALUES (?, 2, 'Fix it', 'v2', ?, 'planner', ?)",
            (task_id, SHA2, stamp),
        )
    # 1: claimed on revision 1, then the brief changed under the live lease
    event(1, MANAGER.name, "created", created)
    event(1, ALICE.name, "claimed", claim)
    event(1, ALICE.name, "status", running)
    event(1, MANAGER.name, "revised", revised)
    # 2: the grant event is missing: the binding cannot be established
    event(2, MANAGER.name, "created", created)
    event(2, MANAGER.name, "revised", revised)
    # 3: revised first, then claimed: bound to revision 2
    event(3, MANAGER.name, "created", created)
    event(3, MANAGER.name, "revised", revised)
    event(3, BOB.name, "claimed", claim)
    event(3, BOB.name, "status", running)
    conn.execute("COMMIT")
    repo.close()


def _rows(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT id, task_id, ts, actor, type, data FROM events").fetchall()
    finally:
        conn.close()


@pytest.fixture
def upgraded(tmp_path: Path) -> tuple[SqliteRepository, FakeClock, list[tuple[Any, ...]]]:
    clock = FakeClock()
    path = tmp_path / "v1.db"
    _v1_database(path, clock)
    before = _rows(path)
    return SqliteRepository(path), clock, before


def test_the_upgrade_reconstructs_bindings_and_keeps_events(
    upgraded: tuple[SqliteRepository, FakeClock, list[tuple[Any, ...]]],
) -> None:
    repo, _, before = upgraded
    try:
        assert repo.schema_version() == len(load_migrations())
        bound = {t: repo.get_task(t) for t in (1, 2, 3)}
        assert (bound[1].claimed_revision, bound[1].claimed_sha256) == (1, SHA1)  # type: ignore[union-attr]
        assert bound[1].needs_ack  # type: ignore[union-attr]
        assert (bound[2].claimed_revision, bound[2].claimed_sha256) == (0, None)  # type: ignore[union-attr]
        assert bound[2].needs_ack  # type: ignore[union-attr]
        assert (bound[3].claimed_revision, bound[3].needs_ack) == (2, False)  # type: ignore[union-attr]
        assert _rows(Path(repo.path))[: len(before)] == before  # no stored event rewritten
        assert repo.event_formats() == EventFormats(len(before), len(before))
    finally:
        repo.close()


def test_a_legacy_grant_must_acknowledge_the_newer_revision(
    upgraded: tuple[SqliteRepository, FakeClock, list[tuple[Any, ...]]],
) -> None:
    repo, clock, _ = upgraded
    try:
        service = DispatchService(repo, clock)
        for task_id in (1, 2):
            with pytest.raises(StaleRevision):
                service.report_status(ALICE, task_id, 1, TaskStatus.DONE, revision=2)
            assert service.get_task(task_id).status is TaskStatus.RUNNING
            acked = service.acknowledge(ALICE, task_id, 1, 2)
            done = service.report_status(
                ALICE, task_id, acked.generation, TaskStatus.DONE, revision=2
            )
            assert done.status is TaskStatus.DONE
        assert service.report_status(BOB, 3, 1, TaskStatus.DONE, revision=2).status is (
            TaskStatus.DONE
        )
    finally:
        repo.close()


def test_replay_reads_legacy_events_with_the_legacy_rules(
    upgraded: tuple[SqliteRepository, FakeClock, list[tuple[Any, ...]]],
) -> None:
    repo, clock, _ = upgraded
    try:
        service = DispatchService(repo, clock)
        acked = service.acknowledge(ALICE, 1, 1, 2)
        service.report_status(ALICE, 1, acked.generation, TaskStatus.DONE, revision=2)
        events = [e for e in repo.get_events() if e.task_id in (1, 3)]
        snapshots = {t: service.get_task(t) for t in (1, 3)}
        legacy = check_invariants(
            events,
            managers=[MANAGER.name],
            snapshots=snapshots,
            formats=repo.event_formats(),
        )
        assert all(c.ok for c in legacy), [c for c in legacy if not c.ok]
        strict = check_invariants(events, managers=[MANAGER.name], snapshots=snapshots)
        well_formed = next(c for c in strict if c.name == "well_formed_history")
        assert not well_formed.ok
        assert "claimed without 'revision'" in well_formed.detail
    finally:
        repo.close()
