"""Database-level guarantees that SQLite's REPLACE semantics used to bypass (H4), consistent
read snapshots (M2), lock-then-clock (D2) and the schema upgrade path."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

from dispatchboard.clock import FakeClock, to_iso
from dispatchboard.models import TaskFilter, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository, load_migrations

from .conftest import ALICE, MANAGER

STAMP = to_iso(FakeClock().now())


@pytest.fixture
def seeded(service: DispatchService) -> int:
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(ALICE, task_id)
    return task_id


def test_recursive_triggers_are_on_for_every_connection(repo: SqliteRepository) -> None:
    assert repo.raw_connection().execute("PRAGMA recursive_triggers").fetchone()[0] == 1
    seen: list[int] = []

    def other_thread() -> None:
        seen.append(repo.raw_connection().execute("PRAGMA recursive_triggers").fetchone()[0])

    worker = threading.Thread(target=other_thread)
    worker.start()
    worker.join()
    assert seen == [1]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT OR REPLACE INTO events (id, task_id, ts, actor, type, data)"
        " VALUES (1, 1, ?, 'mallory', 'created', '{}')",
        "REPLACE INTO events (id, task_id, ts, actor, type, data)"
        " VALUES (1, 1, ?, 'mallory', 'created', '{}')",
        "INSERT INTO events (id, task_id, ts, actor, type, data)"
        " VALUES (1, 1, ?, 'mallory', 'created', '{}')"
        " ON CONFLICT(id) DO UPDATE SET actor = excluded.actor",
    ],
    ids=["insert-or-replace", "replace", "upsert"],
)
def test_events_cannot_be_replaced(repo: SqliteRepository, seeded: int, sql: str) -> None:
    before = repo.get_events()
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(sql, (STAMP,))
    assert repo.get_events() == before


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT OR REPLACE INTO brief_revisions VALUES (1, 1, 'forged', 'b', ?, 'mallory', ?)",
        "REPLACE INTO brief_revisions VALUES (1, 1, 'forged', 'b', ?, 'mallory', ?)",
        "INSERT INTO brief_revisions VALUES (1, 1, 'forged', 'b', ?, 'mallory', ?)"
        " ON CONFLICT(task_id, revision) DO UPDATE SET title = excluded.title",
    ],
    ids=["insert-or-replace", "replace", "upsert"],
)
def test_revisions_cannot_be_replaced(repo: SqliteRepository, seeded: int, sql: str) -> None:
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match=r"immutable|in order"):
        conn.execute(sql, ("0" * 64, STAMP))
    assert repo.get_revisions(seeded)[0].title == "t"


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT OR REPLACE INTO tasks (id, status, created_by, created_at, updated_at,"
        " current_revision, generation) VALUES (1, 'queued', 'x', ?, ?, 1, 0)",
        "REPLACE INTO tasks (id, status, created_by, created_at, updated_at,"
        " current_revision, generation) VALUES (1, 'queued', 'x', ?, ?, 1, 0)",
        "INSERT INTO tasks (id, status, created_by, created_at, updated_at, current_revision)"
        " VALUES (1, 'queued', 'x', ?, ?, 1) ON CONFLICT(id) DO UPDATE SET generation = 0",
        "UPDATE OR REPLACE tasks SET generation = 0 WHERE id = 1 AND ? = ?",
    ],
    ids=["insert-or-replace", "replace", "upsert", "update-or-replace"],
)
def test_tasks_cannot_be_replaced_or_rewound(repo: SqliteRepository, seeded: int, sql: str) -> None:
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match=r"cannot be deleted|never decrease"):
        conn.execute(sql, (STAMP, STAMP))
    assert repo.get_task(seeded) is not None
    assert repo.get_task(seeded).generation == 1  # type: ignore[union-attr]


def test_the_guarantee_depends_on_recursive_triggers(repo: SqliteRepository, seeded: int) -> None:
    """Documents the boundary: a connection that switches recursive triggers off can rewrite
    history with REPLACE. The board's own connections never do."""
    conn = sqlite3.connect(repo.path, isolation_level=None)
    try:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute(
            "REPLACE INTO events (id, task_id, ts, actor, type, data)"
            " VALUES (1, 1, ?, 'mallory', 'created', '{}')",
            (STAMP,),
        )
        assert conn.execute("SELECT actor FROM events WHERE id = 1").fetchone()[0] == "mallory"
    finally:
        conn.close()


def test_upgrade_from_the_first_schema_keeps_events_and_ids(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    repo = SqliteRepository(path, migrate=False)
    repo.migrate(target=1)
    conn = repo.raw_connection()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO tasks (status, created_by, created_at, updated_at, current_revision,"
        " generation) VALUES ('queued', 'planner', ?, ?, 1, 0)",
        (STAMP, STAMP),
    )
    conn.execute(
        "INSERT INTO brief_revisions VALUES (1, 1, 'old', 'b', ?, 'planner', ?)", ("a" * 64, STAMP)
    )
    for i in range(5):
        conn.execute(
            "INSERT INTO events (task_id, ts, actor, type, data) VALUES (1, ?, 'planner', 'note',"
            " ?)",
            (STAMP, f'{{"text": "n{i}"}}'),
        )
    conn.execute("COMMIT")
    repo.close()

    upgraded = SqliteRepository(path)
    try:
        assert upgraded.schema_version() == len(load_migrations())
        assert [e.id for e in upgraded.get_events()] == [1, 2, 3, 4, 5]
        service = DispatchService(upgraded, FakeClock())
        service.add_note(MANAGER, 1, None, "after the upgrade")
        assert upgraded.max_event_id() == 6  # AUTOINCREMENT survived the table rebuild
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            upgraded.raw_connection().execute("DELETE FROM events")
    finally:
        upgraded.close()


def test_snapshot_reads_one_committed_state(
    repo: SqliteRepository, service: DispatchService
) -> None:
    task_id = service.create_task(MANAGER, "t", "v1").id
    with repo.snapshot() as view:
        first = view.get_task(task_id)
        # a write commits from another connection while the snapshot is open
        writer = SqliteRepository(repo.path)
        try:
            DispatchService(writer, FakeClock()).revise_task(
                MANAGER, task_id, "t", "v2", expected_revision=1
            )
        finally:
            writer.close()
        revisions = view.get_revisions(task_id)
        tasks, total = view.list_tasks(TaskFilter())
    assert first is not None
    assert first.revision == 1
    assert [r.revision for r in revisions] == [1]  # same snapshot: revision 2 is not visible
    assert total == len(tasks) == 1
    assert repo.get_task(task_id).revision == 2  # type: ignore[union-attr]


def test_detail_comes_from_one_snapshot(
    repo: SqliteRepository, service: DispatchService, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = service.create_task(MANAGER, "t", "v1").id
    from dispatchboard.storage import sqlite as sqlite_mod

    original = sqlite_mod.SqliteReadView.get_revisions
    raced = False

    def racing(self: sqlite_mod.SqliteReadView, *a: object, **k: object) -> object:
        nonlocal raced
        if not raced:  # commit a revision between reading the task and reading its revisions
            raced = True
            other = SqliteRepository(repo.path)
            try:
                DispatchService(other, FakeClock()).revise_task(
                    MANAGER, task_id, "t", "v2", expected_revision=1
                )
            finally:
                other.close()
        return original(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite_mod.SqliteReadView, "get_revisions", racing)
    detail = service.get_task_detail(task_id)
    assert detail.task.revision == max(r.revision for r in detail.revisions) == 1


def test_the_timestamp_is_taken_after_the_task_lock(repo: SqliteRepository) -> None:
    """Lock first, then read the clock: with a row-locking store, ``get_task`` is where the
    lock is taken, so the service must not read the clock before it (D2)."""
    order: list[str] = []

    class SpyClock:
        def now(self) -> datetime:
            order.append("clock")
            return FakeClock().now()

    class Recorder:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> object:
            attr = getattr(self._inner, name)
            if name == "get_task":

                def wrapped(*a: object, **k: object) -> object:
                    order.append("get_task")
                    return attr(*a, **k)

                return wrapped
            return attr

    class SpyRepo(SqliteRepository):
        @contextmanager
        def transaction(self, clock: object = None) -> Iterator[object]:  # type: ignore[override]
            with super().transaction(clock) as uow:  # type: ignore[arg-type]
                order.append("lock")
                yield Recorder(uow)

    spy_repo = SpyRepo(repo.path)
    try:
        service = DispatchService(spy_repo, SpyClock())
        task_id = service.create_task(MANAGER, "t", "b").id
        for call in (
            lambda: service.claim(ALICE, task_id),
            lambda: service.renew(ALICE, task_id, 1),
            lambda: service.report_progress(ALICE, task_id, 1, percent=5),
        ):
            order.clear()
            call()
            assert order[:3] == ["lock", "get_task", "clock"], order
            assert order.count("clock") == 1
        assert spy_repo.get_task(task_id).status is TaskStatus.RUNNING  # type: ignore[union-attr]
    finally:
        spy_repo.close()
