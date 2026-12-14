"""The CLI never deletes, migrates or alters a file this project did not create (C1, M10)."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from dispatchboard import cli
from dispatchboard.config import DEMO_DB
from dispatchboard.storage.sqlite import (
    APPLICATION_ID,
    ForeignDatabaseError,
    SqliteRepository,
    inspect_database,
    load_migrations,
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _foreign_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO customers (name) VALUES ('important row')")
    conn.commit()
    conn.close()
    return path


def _text_file(path: Path) -> Path:
    path.write_text("meeting notes that must survive\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """``uvicorn.run`` that starts the app and stops it at once, as a real server does when it
    is stopped: the lifespan runs, so the app closes the database it opened. A stub that skips
    the lifespan leaves the file open, and Windows refuses to delete an open file."""
    import uvicorn
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def run(app: FastAPI, **_: object) -> None:
        with TestClient(app):
            pass

    monkeypatch.setattr(uvicorn, "run", run)


COMMANDS: list[list[str]] = [
    ["seed", "--tasks", "3"],
    ["seed", "--tasks", "3", "--reset"],
    ["serve", "--demo", "--seed-tasks", "3", "--no-live", "--quiet"],
    ["serve", "--demo", "--seed-tasks", "3", "--no-live", "--quiet", "--reset"],
    ["serve", "--quiet"],
    ["eval"],
    ["eval", "--demo-data"],
]


@pytest.mark.parametrize("make", [_foreign_db, _text_file], ids=["sqlite-db", "text-file"])
@pytest.mark.parametrize("command", COMMANDS, ids=lambda c: " ".join(c))
def test_unrelated_files_survive_every_command(
    tmp_path: Path, make: Callable[[Path], Path], command: list[str]
) -> None:
    target = make(tmp_path / "precious.db")
    before = _digest(target)
    code = cli.main([*command, "--db", str(target)])
    assert code != 0
    assert _digest(target) == before
    assert not Path(f"{target}-wal").exists()
    if make is _foreign_db:
        rows = sqlite3.connect(target).execute("SELECT name FROM customers").fetchall()
        assert rows == [("important row",)]


def test_the_repository_refuses_foreign_files(tmp_path: Path) -> None:
    for target in (_foreign_db(tmp_path / "a.db"), _text_file(tmp_path / "b.txt")):
        before = _digest(target)
        with pytest.raises(ForeignDatabaseError):
            SqliteRepository(target)
        assert _digest(target) == before
    folder = tmp_path / "folder"
    folder.mkdir()
    assert inspect_database(folder) == "foreign"


def test_inspect_database_kinds(tmp_path: Path) -> None:
    assert inspect_database(tmp_path / "missing.db") == "missing"
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert inspect_database(empty) == "empty"
    blank = tmp_path / "blank.db"
    sqlite3.connect(blank).execute("PRAGMA user_version = 1").close()
    assert inspect_database(blank) == "empty"
    board = tmp_path / "board.db"
    SqliteRepository(board).close()
    assert inspect_database(board) == "board"
    app_id = sqlite3.connect(board).execute("PRAGMA application_id").fetchone()[0]
    assert app_id == APPLICATION_ID
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("PRAGMA application_id = 42")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    assert inspect_database(other) == "foreign"


def test_a_first_release_database_is_recognised_and_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    repo = SqliteRepository(path, migrate=False)
    repo.migrate(target=1)
    repo.close()
    assert sqlite3.connect(path).execute("PRAGMA application_id").fetchone()[0] == 0
    assert inspect_database(path) == "board"
    upgraded = SqliteRepository(path)
    try:
        assert upgraded.schema_version() == len(load_migrations())
    finally:
        upgraded.close()
    assert inspect_database(path) == "board"


def test_seed_never_deletes_an_existing_board_without_reset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "board.db"
    SqliteRepository(db).close()  # an empty board database (zero tasks)
    before = _digest(db)
    assert cli.main(["seed", "--tasks", "3", "--db", str(db)]) == 1
    assert "--reset" in capsys.readouterr().err
    assert _digest(db) == before
    assert cli.main(["seed", "--tasks", "3", "--db", str(db), "--reset"]) == 0
    assert "seeded 3 tasks" in capsys.readouterr().out


def _task_count(path: Path | str) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    finally:
        conn.close()


def test_demo_reuses_an_existing_board_and_replaces_it_only_with_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R4: nothing that exists is recreated without --reset, not even the demo database."""
    monkeypatch.chdir(tmp_path)
    args = ["serve", "--demo", "--seed-tasks", "3", "--no-live", "--quiet"]
    assert cli.main(args) == 0
    assert inspect_database(DEMO_DB) == "board"
    assert cli.main([*args[:2], "--seed-tasks", "5", "--no-live", "--quiet"]) == 0
    assert "using the existing demo database" in capsys.readouterr().out
    assert _task_count(DEMO_DB) == 3  # kept, not reseeded
    custom = tmp_path / "mine.db"
    assert cli.main([*args, "--db", str(custom)]) == 0  # a new path is fine
    again = [*args[:2], "--seed-tasks", "5", "--no-live", "--quiet", "--db", str(custom)]
    assert cli.main(again) == 0
    assert _task_count(custom) == 3
    capsys.readouterr()
    assert cli.main([*args, "--db", str(custom), "--reset"]) == 0
    assert _task_count(custom) == 3


def test_eval_on_a_missing_database_fails_clearly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "typo.db"
    assert cli.main(["eval", "--db", str(db)]) == 1
    err = capsys.readouterr().err
    assert "does not exist" in err
    assert "--demo-data" in err
    assert not db.exists()
    assert cli.main(["eval", "--db", str(db), "--format", "md", "--demo-data"]) == 0
    assert "# Agent evaluation report" in capsys.readouterr().out
    assert inspect_database(db) == "board"


def test_demo_mode_binds_loopback_only(capsys: pytest.CaptureFixture[str]) -> None:
    for args in (["--demo"], ["--demo-tokens"]):
        assert cli.main(["serve", *args, "--host", "0.0.0.0", "--quiet"]) == cli.EXIT_USAGE
        assert "--allow-remote-demo" in capsys.readouterr().err


# -- N8: ownership needs the marker, the ownership row and the exact schema ------------------

DESTRUCTIVE = [
    ["seed", "--tasks", "3", "--reset"],
    ["serve", "--demo", "--seed-tasks", "3", "--no-live", "--quiet", "--reset"],
]


def _survives(path: Path, *extra: Path) -> None:
    files = [path, *extra]
    before = [_digest(f) for f in files]
    for command in DESTRUCTIVE:
        assert cli.main([*command, "--db", str(path)]) != 0, command
        assert [_digest(f) for f in files] == before, command


def _marked(path: Path, *, owner: bool = True) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("CREATE TABLE important (x TEXT)")
    conn.execute("INSERT INTO important VALUES ('keep me')")
    if owner:
        conn.execute("CREATE TABLE board_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO board_meta VALUES ('schema_owner', 'agent-dispatch-board')")
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT"
            " NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO schema_migrations VALUES (1, 'initial', 'x'), (2, 'board_marker', 'x')"
        )
    conn.commit()
    conn.close()
    return path


def test_a_misleading_marker_does_not_make_a_board(tmp_path: Path) -> None:
    """The reviewer's case: the right application id (and even an ownership row and migration
    records) on someone else's schema."""
    for name, owner in (("marker-only.db", False), ("marker-and-meta.db", True)):
        target = _marked(tmp_path / name, owner=owner)
        assert inspect_database(target) == "foreign"
        _survives(target)
        assert sqlite3.connect(target).execute("SELECT x FROM important").fetchall() == [
            ("keep me",)
        ]


def test_a_look_alike_first_release_schema_is_foreign(tmp_path: Path) -> None:
    """Tables with the first release's names (and its migration record) but other columns."""
    target = tmp_path / "lookalike.db"
    conn = sqlite3.connect(target)
    for table in ("tasks", "brief_revisions", "events"):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, payload BLOB)")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT"
        " NOT NULL, applied_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schema_migrations VALUES (1, 'initial', 'x')")
    conn.commit()
    conn.close()
    assert inspect_database(target) == "foreign"
    _survives(target)


def test_a_board_with_extra_tables_or_without_its_owner_row_is_refused(tmp_path: Path) -> None:
    extra = tmp_path / "extra.db"
    SqliteRepository(extra).close()
    conn = sqlite3.connect(extra)
    conn.execute("CREATE TABLE notes_of_another_app (x)")
    conn.commit()
    conn.close()
    assert inspect_database(extra) == "foreign"
    _survives(extra)
    orphan = tmp_path / "orphan.db"
    SqliteRepository(orphan).close()
    conn = sqlite3.connect(orphan)
    conn.execute("DELETE FROM board_meta")
    conn.commit()
    conn.close()
    assert inspect_database(orphan) == "foreign"
    _survives(orphan)


def test_sidecars_that_do_not_belong_are_never_removed(tmp_path: Path) -> None:
    # a stray -wal next to a missing main file
    lonely = tmp_path / "lonely.db"
    stray = _text_file(tmp_path / "lonely.db-wal")
    assert inspect_database(lonely) == "foreign"
    _survives(stray)  # the commands refuse, and the stray file is untouched
    assert not lonely.exists()
    # a foreign -shm next to a real board database
    board = tmp_path / "board.db"
    SqliteRepository(board).close()
    shm = _text_file(tmp_path / "board.db-shm")
    assert inspect_database(board) == "foreign"
    _survives(board, shm)


def test_the_sidecars_of_a_board_being_written_can_be_inspected(tmp_path: Path) -> None:
    """Another process may be writing to the board. On Windows SQLite then holds mandatory
    byte-range locks inside the -shm file, so only the header bytes may be read."""
    board = tmp_path / "board.db"
    repo = SqliteRepository(board)
    writer = sqlite3.connect(board, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert inspect_database(board) == "board"
        assert cli._shm_is_sqlite_index(Path(f"{board}-shm"))
        SqliteRepository(board, migrate=False).close()  # what a second process does first
    finally:
        writer.execute("ROLLBACK")
        writer.close()
        repo.close()


# -- R4: the reviewer's false positives, and resets need both markers -------------------------


def _altered_board(path: Path, sql: str) -> Path:
    SqliteRepository(path).close()
    conn = sqlite3.connect(path)
    conn.executescript(sql)
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE sqliteXimportant (x TEXT); INSERT INTO sqliteXimportant VALUES ('keep');",
        "CREATE VIEW important AS SELECT 'keep' AS x;",
        "DROP TRIGGER events_no_update;"
        " CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT 1; END;",
        "CREATE INDEX idx_extra ON tasks (priority);",
    ],
    ids=["underscore-wildcard", "view", "altered-trigger", "extra-index"],
)
def test_the_reviewers_look_alikes_are_foreign(tmp_path: Path, sql: str) -> None:
    target = _altered_board(tmp_path / "altered.db", sql)
    assert inspect_database(target) == "foreign"
    _survives(target)


def test_a_markerless_first_release_board_can_be_migrated_but_never_reset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "v1.db"
    repo = SqliteRepository(path, migrate=False)
    repo.migrate(target=1)
    repo.close()
    assert inspect_database(path) == "board"
    before = _digest(path)
    for command in DESTRUCTIVE:
        assert cli.main([*command, "--db", str(path)]) != 0, command
        assert "never reset" in capsys.readouterr().err
        assert _digest(path) == before
    upgraded = SqliteRepository(path)  # opening it migrates it (non-destructive)
    try:
        assert upgraded.schema_version() == len(load_migrations())
    finally:
        upgraded.close()


def test_a_reset_refuses_a_log_or_journal_next_to_the_board(tmp_path: Path) -> None:
    for suffix, content in (("-wal", b"\x37\x7f\x06\x82" + b"\0" * 28), ("-journal", b"")):
        board = tmp_path / f"board{suffix}.db"
        SqliteRepository(board).close()
        side = Path(f"{board}{suffix}")
        side.write_bytes(content)
        before = (_digest(board), side.read_bytes())
        assert cli.main(["seed", "--tasks", "3", "--reset", "--db", str(board)]) != 0
        assert (_digest(board), side.read_bytes()) == before


def test_a_reset_refuses_a_shared_memory_file_it_cannot_attribute(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A nonempty -shm with SQLite's version number in its first bytes may still be someone
    else's data: nothing in it names its database, so a reset refuses instead of deleting it."""
    board = tmp_path.resolve() / "board.db"
    SqliteRepository(board).close()
    side = Path(f"{board}-shm")
    side.write_bytes((3007000).to_bytes(4, "little") + b"unrelated payload")
    before = (_digest(board), side.read_bytes())
    assert cli.main(["seed", "--tasks", "3", "--reset", "--db", str(board)]) != 0
    assert (_digest(board), side.read_bytes()) == before
    assert "board.db-shm" in capsys.readouterr().err


def test_a_reset_of_a_board_still_open_elsewhere_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Windows refuses to delete a file that another process has open: the reset says so
    instead of crashing, and nothing is deleted."""
    board = tmp_path.resolve() / "board.db"
    SqliteRepository(board).close()
    before = _digest(board)
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == board:
            raise PermissionError(13, "The file is in use by another process", str(self))
        real_unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert cli.main(["seed", "--tasks", "3", "--reset", "--db", str(board)]) != 0
    assert "stop every process using the board" in capsys.readouterr().err
    assert _digest(board) == before


def test_a_reset_through_a_linked_directory_is_refused(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    board = real_dir / "board.db"
    SqliteRepository(board).close()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real_dir, target_is_directory=True)
    except OSError:  # pragma: no cover - no symlink permission (Windows)
        pytest.skip("symlinks are not available")
    before = _digest(board)
    for command in DESTRUCTIVE:
        assert cli.main([*command, "--db", str(linked / "board.db")]) != 0
    assert _digest(board) == before


def test_path_aliases_are_refused(tmp_path: Path) -> None:

    real = tmp_path / "real.db"
    SqliteRepository(real).close()
    link = tmp_path / "link.db"
    try:
        link.symlink_to(real)
    except OSError:  # pragma: no cover - no symlink permission (Windows)
        pytest.skip("symlinks are not available")
    before = _digest(real)
    for command in DESTRUCTIVE:
        assert cli.main([*command, "--db", str(link)]) != 0
    assert _digest(real) == before
    hard = tmp_path / "hard.db"
    try:
        hard.hardlink_to(real)
    except OSError:  # pragma: no cover
        pytest.skip("hard links are not available")
    for command in DESTRUCTIVE:
        assert cli.main([*command, "--db", str(hard)]) != 0
    assert _digest(real) == before
