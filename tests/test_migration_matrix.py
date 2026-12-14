"""Every upgrade path converges (item 8): a fresh board, a first-release board, a second-release
board, a board brought to schema 3 by the third release's edited migration 0003, and a
second-release board the third release had upgraded to schema 6.

The fixtures were written by those releases' own code (tests/fixtures/legacy/make_fixtures.py).
After opening them with the current code every path has the same schema, digests for every
applied migration, the same state for the tasks they share, and passes strict replay.
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dispatchboard.clock import FakeClock
from dispatchboard.models import Actor, EventFormats, Role, Task, TaskFilter, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import all_ok, check_invariants
from dispatchboard.storage import sqlite as storage
from dispatchboard.storage.sqlite import (
    KNOWN_MIGRATION_VARIANTS,
    MigrationChecksumError,
    SqliteRepository,
    expected_fingerprint,
    load_migrations,
    migration_sha256,
)

FIXTURES = Path(__file__).parent / "fixtures" / "legacy"
LATEST = len(load_migrations())
PATHS = ["fresh", "v1", "v3", "v3-edited", "v6"]
# (status, revision, generation holder, claimed revision, completed revision) per shared task
SHARED: dict[str, tuple[str, int, str | None, int | None, int | None]] = {
    "plain done": ("done", 1, "worker-a", 1, 1),
    "done after a revision under the grant": ("done", 2, "worker-a", 2, 2),
    "reopened": ("queued", 2, None, None, None),  # R8: the revoked grant has no binding
    "live grant, newer brief": ("running", 2, "worker-b", 1, None),  # must acknowledge
    "running": ("running", 1, "worker-b", 1, None),
}
FIRST_RELEASE = {"v1", "v3-edited"}  # written by the first release
FORMATS = {
    "fresh": EventFormats(0, 0),
    "v1": EventFormats(26, 26),
    "v3": EventFormats(1, 48),
    "v3-edited": EventFormats(26, 26),
    "v6": EventFormats(1, 48),
}


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("make_fixtures", FIXTURES / "make_fixtures.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["make_fixtures"] = module
    spec.loader.exec_module(module)
    return module


def _open(name: str, tmp_path: Path) -> SqliteRepository:
    path = tmp_path / f"{name}.db"
    if name == "fresh":
        gen = _generator()
        repo = SqliteRepository(path)
        clock = FakeClock()
        gen.scenario(gen.Era(DispatchService(repo, clock, max_ttl=86_400), clock))
        return repo
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / f"{name}.sql").read_text(encoding="utf-8"))
    conn.close()
    return SqliteRepository(path)


def _tasks(repo: SqliteRepository) -> dict[str, Task]:
    tasks, _ = repo.list_tasks(TaskFilter(limit=500, order="id"))
    return {t.title: t for t in tasks}


@pytest.mark.parametrize("name", PATHS)
def test_every_upgrade_path_converges(name: str, tmp_path: Path) -> None:
    repo = _open(name, tmp_path)
    try:
        assert repo.schema_version() == LATEST
        conn = repo.raw_connection()
        assert storage._fingerprint(conn) == expected_fingerprint(LATEST)
        digests = repo.migration_digests()
        files = {v: migration_sha256(sql) for v, _, sql in load_migrations()}
        assert set(digests) == set(files)
        for version, digest in digests.items():
            assert digest in KNOWN_MIGRATION_VARIANTS.get(version, frozenset()) | {files[version]}
        assert repo.event_formats() == FORMATS[name]
        tasks = _tasks(repo)
        for title, (status, revision, holder, claimed, completed) in SHARED.items():
            t = tasks[title]
            if title == "done after a revision under the grant" and name in FIRST_RELEASE:
                claimed = 1  # the first release had no acknowledgement: the grant stayed on 1
            got = (t.status.value, t.revision, t.generation_holder, t.claimed_revision)
            assert got == (status, revision, holder, claimed), (name, title)
            assert t.completed_revision == completed, (name, title)
            if t.status is TaskStatus.DONE:
                expected = "recorded" if name == "fresh" else "legacy"
                assert t.completion_attribution == expected, (name, title)
        checks = check_invariants(
            repo.iter_events(),
            managers=["planner"],
            snapshots={t.id: t for t in tasks.values()},
            formats=repo.event_formats(),
        )
        assert all_ok(checks), (name, [c for c in checks if not c.ok])
    finally:
        repo.close()


@pytest.mark.parametrize("name", ["v1", "v3", "v6"])
def test_upgraded_boards_keep_working(name: str, tmp_path: Path) -> None:
    """The live legacy grant must acknowledge, then completes; replay still passes."""
    repo = _open(name, tmp_path)
    try:
        # while the fixture's one-hour lease is still live
        service = DispatchService(repo, FakeClock(datetime(2025, 1, 6, 9, 30, tzinfo=UTC)))
        live = _tasks(repo)["live grant, newer brief"]
        acked = service.acknowledge(
            Actor("worker-b", Role.WORKER),
            live.id,
            live.generation,
            live.revision,
        )
        assert acked.claimed_revision == live.revision
        tasks = _tasks(repo)
        checks = check_invariants(
            repo.iter_events(),
            managers=["planner"],
            snapshots={t.id: t for t in tasks.values()},
            formats=repo.event_formats(),
        )
        assert all_ok(checks), [c for c in checks if not c.ok]
    finally:
        repo.close()


def test_both_known_versions_of_0003_are_accepted_and_nothing_else(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    SqliteRepository(path).close()
    for variant in sorted(KNOWN_MIGRATION_VARIANTS[3]):
        conn = sqlite3.connect(path)
        conn.execute("UPDATE schema_migrations SET sha256 = ? WHERE version = 3", (variant,))
        conn.commit()
        conn.close()
        SqliteRepository(path).close()  # opens and migrates
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_migrations SET sha256 = ? WHERE version = 3", ("0" * 64,))
    conn.commit()
    conn.close()
    with pytest.raises(MigrationChecksumError, match="migration 3"):
        SqliteRepository(path)


def test_an_edited_migration_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "board.db"
    SqliteRepository(path).close()
    original = load_migrations()

    def edited() -> list[tuple[int, str, str]]:
        return [(v, n, sql + "\n-- edited\n" if v == 2 else sql) for v, n, sql in original]

    monkeypatch.setattr(storage, "load_migrations", edited)
    repo = SqliteRepository(path, migrate=False)
    try:
        with pytest.raises(MigrationChecksumError, match="migration 2"):
            repo.migrate()
    finally:
        repo.close()


def test_an_unknown_edit_of_the_bundled_0003_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0003 has two accepted variants, but the bundled file itself must be one of them."""
    path = tmp_path / "board.db"
    SqliteRepository(path).close()
    original = load_migrations()

    def edited() -> list[tuple[int, str, str]]:
        return [(v, n, sql + "\n-- edited\n" if v == 3 else sql) for v, n, sql in original]

    monkeypatch.setattr(storage, "load_migrations", edited)
    repo = SqliteRepository(path, migrate=False)
    try:
        with pytest.raises(MigrationChecksumError, match="migration 3"):
            repo.migrate()
    finally:
        repo.close()


def test_a_board_refused_while_opening_is_not_left_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal comes after the connection was made, and the caller never gets the object to
    close it: the constructor closes it. Windows refuses to delete a file that is still open."""
    path = tmp_path / "board.db"
    SqliteRepository(path).close()
    original = load_migrations()

    def edited() -> list[tuple[int, str, str]]:
        return [(v, n, sql + "\n-- edited\n" if v == 2 else sql) for v, n, sql in original]

    monkeypatch.setattr(storage, "load_migrations", edited)
    closed: list[SqliteRepository] = []
    real_close = SqliteRepository.close

    def close(self: SqliteRepository) -> None:
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(SqliteRepository, "close", close)
    with pytest.raises(MigrationChecksumError, match="migration 2"):
        SqliteRepository(path)
    assert len(closed) == 1
    path.unlink()  # the traceback still holds the object, but no longer an open file


def test_a_connection_whose_setup_fails_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection is registered for close() only after its pragmas ran; one that fails
    before that (e.g. switching to WAL while the board is locked) is closed right away."""
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    class Failing(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if sql.startswith("PRAGMA journal_mode"):
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, *args)

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, factory=Failing, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    path = tmp_path / "board.db"
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        SqliteRepository(path)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
    path.unlink()


def test_the_bundled_0003_is_the_original(tmp_path: Path) -> None:
    sql = next(s for v, _, s in load_migrations() if v == 3)
    assert migration_sha256(sql) == (
        "e3322f3eff4c77f3f5a307e190cd0ee0cd6282e5e4405170939d6a684e40f086"
    )
    # and it still backfills as the second release did (migration 0004 recomputes it)
    assert "UPDATE tasks" in sql
