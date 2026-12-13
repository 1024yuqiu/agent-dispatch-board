"""Storage layer: migrations, database-level immutability and the read helpers."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from dispatchboard.clock import FakeClock, to_iso
from dispatchboard.models import EventType, TaskFilter, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.storage.sqlite import SqliteRepository, _split_statements, load_migrations

from .conftest import ALICE, BOB, MANAGER


@pytest.fixture
def populated(service: DispatchService) -> DispatchService:
    a = service.create_task(MANAGER, "Fix 100% of the bugs", "a", priority=1, labels=["api"]).id
    b = service.create_task(MANAGER, "Write docs", "b", labels=["docs", "sim"]).id
    service.create_task(MANAGER, "Refactor_storage", "c", priority=3)
    service.claim(ALICE, a)
    gen = service.claim(BOB, b).generation
    service.report_status(BOB, b, gen, TaskStatus.DONE, revision=1)
    return service


def test_migrations_are_applied_once(repo: SqliteRepository) -> None:
    assert repo.schema_version() == len(load_migrations())
    assert repo.migrate() == 0
    second = SqliteRepository(repo.path)
    try:
        assert second.schema_version() == len(load_migrations())
    finally:
        second.close()


def test_wal_mode_and_foreign_keys(repo: SqliteRepository) -> None:
    conn = repo.raw_connection()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE brief_revisions SET title = 'tampered'",
        "UPDATE brief_revisions SET created_by = 'someone-else' WHERE revision = 1",
        "DELETE FROM brief_revisions",
    ],
)
def test_revisions_are_immutable_in_the_database(
    service: DispatchService, repo: SqliteRepository, sql: str
) -> None:
    service.create_task(MANAGER, "t", "b")
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute(sql)
    assert repo.get_revisions(1)[0].title == "t"


@pytest.mark.parametrize(
    "sql",
    ["UPDATE events SET actor = 'mallory'", "UPDATE events SET data = '{}'", "DELETE FROM events"],
)
def test_event_log_is_append_only_in_the_database(
    service: DispatchService, repo: SqliteRepository, sql: str
) -> None:
    service.create_task(MANAGER, "t", "b")
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(sql)
    assert repo.max_event_id() == 1


def test_tasks_cannot_be_deleted_and_generation_cannot_decrease(
    service: DispatchService, repo: SqliteRepository
) -> None:
    task_id = service.create_task(MANAGER, "t", "b").id
    service.claim(ALICE, task_id)
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
        conn.execute("DELETE FROM tasks")
    with pytest.raises(sqlite3.IntegrityError, match="never decrease"):
        conn.execute("UPDATE tasks SET generation = 0")


def test_revisions_must_be_sequential(service: DispatchService, repo: SqliteRepository) -> None:
    service.create_task(MANAGER, "t", "b")
    conn = repo.raw_connection()
    with pytest.raises(sqlite3.IntegrityError, match="in order"):
        conn.execute(
            "INSERT INTO brief_revisions VALUES (1, 3, 't', 'b', ?, 'planner', ?)",
            ("0" * 64, to_iso(FakeClock().now())),
        )


def test_task_without_revision_cannot_commit(repo: SqliteRepository) -> None:
    conn = repo.raw_connection()
    stamp = to_iso(FakeClock().now())
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO tasks (status, created_by, created_at, updated_at, current_revision)"
        " VALUES ('queued', 'planner', ?, ?, 1)",
        (stamp, stamp),
    )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("COMMIT")
    conn.execute("ROLLBACK")
    assert repo.get_task(1) is None


def test_transaction_rolls_back_on_deferred_failure(repo: SqliteRepository) -> None:
    stamp = FakeClock().now()
    with pytest.raises(sqlite3.IntegrityError), repo.transaction() as uow:
        uow.insert_task(
            status=TaskStatus.QUEUED, priority=0, labels=[], created_by="x", created_at=stamp
        )
    assert repo.get_task(1) is None
    assert not repo.raw_connection().in_transaction


def test_list_filters(populated: DispatchService, repo: SqliteRepository) -> None:
    def titles(**kwargs: object) -> list[str]:
        tasks, _ = repo.list_tasks(TaskFilter(**kwargs))  # type: ignore[arg-type]
        return [t.title for t in tasks]

    assert titles(order="id") == ["Fix 100% of the bugs", "Write docs", "Refactor_storage"]
    assert titles(order="queue") == ["Refactor_storage", "Fix 100% of the bugs", "Write docs"]
    assert titles(statuses=(TaskStatus.DONE,)) == ["Write docs"]
    assert titles(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), order="id") == [
        "Fix 100% of the bugs",
        "Refactor_storage",
    ]
    assert titles(owner="worker-a") == ["Fix 100% of the bugs"]
    assert titles(created_by="planner", order="id")[0] == "Fix 100% of the bugs"
    assert titles(label="docs") == ["Write docs"]
    assert titles(exclude_label="sim", order="id") == ["Fix 100% of the bugs", "Refactor_storage"]
    # LIKE wildcards in the query are escaped
    assert titles(query="100%") == ["Fix 100% of the bugs"]
    assert titles(query="Fix_100") == []  # an unescaped "_" would match the space
    assert titles(query="r_storage") == ["Refactor_storage"]
    tasks, total = repo.list_tasks(TaskFilter(order="id", limit=1, offset=1))
    assert total == 3
    assert [t.title for t in tasks] == ["Write docs"]
    tasks, total = repo.list_tasks(TaskFilter(order="id", limit=2, with_total=False))
    assert total == 2


def test_event_reads(populated: DispatchService, repo: SqliteRepository) -> None:
    all_events = repo.get_events()
    assert [e.id for e in all_events] == list(range(1, len(all_events) + 1))
    assert repo.max_event_id() == len(all_events)
    task2 = repo.get_events(task_id=2)
    assert {e.task_id for e in task2} == {2}
    claims = repo.get_events(types=[EventType.CLAIMED])
    assert {e.actor for e in claims} == {"worker-a", "worker-b"}
    assert len(repo.get_events(after_id=3, limit=2)) == 2
    assert [e.id for e in repo.iter_events(batch_size=2)] == [e.id for e in all_events]
    counts = repo.counts_by_status()
    assert counts[TaskStatus.RUNNING] == 1
    assert counts[TaskStatus.DONE] == 1
    assert counts[TaskStatus.QUEUED] == 1
    assert counts[TaskStatus.FAILED] == 0


def test_expired_lease_scan(
    populated: DispatchService, repo: SqliteRepository, clock: FakeClock
) -> None:
    assert repo.expired_lease_task_ids(clock.now()) == []
    later = clock.now() + timedelta(seconds=61)
    assert repo.expired_lease_task_ids(later) == [1]


def test_memory_repository(clock: FakeClock) -> None:
    repo = SqliteRepository(":memory:")
    try:
        service = DispatchService(repo, clock)
        task = service.create_task(MANAGER, "in memory", "b")
        assert repo.get_task(task.id) is not None
        assert repo.schema_version() == len(load_migrations())
    finally:
        repo.close()


def test_connections_are_closed(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "x.db")
    repo.get_events()
    repo.close()
    # a closed repository transparently reconnects
    assert repo.max_event_id() == 0
    repo.close()


def test_split_statements() -> None:
    script = """
    -- leading comment; with a semicolon
    CREATE TABLE a (x INTEGER);
    CREATE TRIGGER t BEFORE DELETE ON a BEGIN
        SELECT RAISE(ABORT, 'no; really');
    END;
    -- trailing comment
    """
    statements = _split_statements(script)
    assert len(statements) == 2
    assert statements[1].rstrip().endswith("END;")
    with pytest.raises(ValueError, match="incomplete"):
        _split_statements("CREATE TABLE b (x INTEGER)")
