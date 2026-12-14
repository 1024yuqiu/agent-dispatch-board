"""SQLite implementation of the repository.

Concurrency model:

* The database runs in WAL mode, so readers never block the single writer.
* Every read-modify-write runs inside ``BEGIN IMMEDIATE``. That takes SQLite's RESERVED lock
  up front, so two processes can never both read a task, decide, and write: the second one waits
  (``busy_timeout``) until the first commits, then reads the new state. The unit of work's
  timestamp is taken after ``BEGIN IMMEDIATE`` returns.
* Composite reads (a task with its revisions and events, a page with its total) run inside one
  read transaction (:meth:`SqliteRepository.snapshot`), so they observe one committed state.
* Connections are per thread and per process. A connection opened before ``fork()`` is never
  reused in the child.

Database-level guarantees and their boundary
--------------------------------------------
Triggers forbid UPDATE and DELETE on events and brief revisions, DELETE on tasks and any
decrease of a task's generation. ``PRAGMA recursive_triggers`` is switched on (and verified) on
every connection this module opens: without it SQLite's REPLACE conflict resolution deletes the
conflicting row *without* firing delete triggers, so ``INSERT OR REPLACE`` could rewrite history.
The guarantees hold for every connection opened through this module. They do not hold against a
connection that turns recursive triggers off, drops the triggers, edits the schema with
``writable_schema`` or edits the file directly: anyone with write access to the file can do that.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any, Literal

from ..clock import Clock, SystemClock, from_iso, to_iso
from ..models import (
    Event,
    EventFormats,
    EventType,
    ReviewMethod,
    ReviewVerdict,
    Revision,
    Task,
    TaskFilter,
    TaskStatus,
)
from .base import IdempotencyRecord

BUSY_TIMEOUT_MS = 30_000
MEMORY = ":memory:"
APPLICATION_ID = 0x44535042  # "DSPB", written by migration 0002
SQLITE_MAGIC = b"SQLite format 3\x00"
BOARD_OWNER = "agent-dispatch-board"  # board_meta.schema_owner, written by migration 0002
_MIGRATIONS_TABLE = (
    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY,"
    " name TEXT NOT NULL, applied_at TEXT NOT NULL)"
)

DatabaseKind = Literal["missing", "empty", "board", "foreign"]


class ForeignDatabaseError(RuntimeError):
    """The path exists but is not a database created by this project."""


class MigrationChecksumError(RuntimeError):
    """A migration was applied from a file that differs from the bundled one."""


# Migration 0003 shipped in two versions: the second release's original (restored and bundled
# again) and the third release's edit, which dropped its backfill. A board may have applied either;
# both are accepted, nothing else is.
KNOWN_MIGRATION_VARIANTS: dict[int, frozenset[str]] = {
    3: frozenset(
        {
            "e3322f3eff4c77f3f5a307e190cd0ee0cd6282e5e4405170939d6a684e40f086",  # original
            "ba52ab9850c592cb42fbf186e86c2d6c1d46f7fb124f0e13625eb2f43aba22f0",  # edited
        }
    )
}


def migration_sha256(sql: str) -> str:
    return hashlib.sha256(sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


# SQLite's own objects are named "sqlite_..."; the underscore must not act as a LIKE wildcard,
# or a user table such as "sqliteXimportant" would be left out of the comparison.
_NOT_INTERNAL = "name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            f"SELECT name FROM sqlite_master WHERE type = 'table' AND {_NOT_INTERNAL}"
        )
    ]


Fingerprint = tuple[tuple[str, str, str, str], ...]


def _fingerprint(conn: sqlite3.Connection) -> Fingerprint:
    """Every schema object (tables, indexes, triggers and views) with its definition, whitespace
    normalized: what a database created by this project's migrations must look like. The
    definitions carry columns, types, defaults, constraints, foreign keys and trigger bodies."""
    return tuple(
        (str(kind), str(name), str(table), " ".join(str(sql or "").split()))
        for kind, name, table, sql in conn.execute(
            f"SELECT type, name, tbl_name, sql FROM sqlite_master WHERE {_NOT_INTERNAL}"
            " ORDER BY type, name"
        )
    )


_EXPECTED: dict[int, Fingerprint] = {}
_EXPECTED_LOCK = threading.Lock()


def expected_fingerprint(version: int) -> Fingerprint:
    """The schema this project's migrations 1..``version`` create (built once, in memory)."""
    with _EXPECTED_LOCK:
        if version not in _EXPECTED:
            conn = sqlite3.connect(MEMORY)
            try:
                conn.execute(_MIGRATIONS_TABLE)
                for number, _, sql in load_migrations():
                    if number > version:
                        break
                    for statement in _split_statements(sql):
                        conn.execute(statement)
                _EXPECTED[version] = _fingerprint(conn)
            finally:
                conn.close()
        return _EXPECTED[version]


_WAL_MAGIC = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
_SHM_VERSION = 3007000


def _sidecars_belong(path: Path) -> bool:
    """``-wal`` / ``-shm`` next to ``path`` look like SQLite's own (or are absent/empty)."""
    wal = Path(f"{path}-wal")
    if wal.exists():
        if not wal.is_file():
            return False
        size = wal.stat().st_size
        if size:
            with wal.open("rb") as fh:
                if fh.read(4) not in _WAL_MAGIC:
                    return False
    shm = Path(f"{path}-shm")
    if shm.exists():
        if not shm.is_file():
            return False
        if shm.stat().st_size:
            # Unbuffered: a buffered read fetches the first 8 KiB, and on Windows SQLite holds
            # mandatory byte-range locks on bytes 120-128 of the -shm file while another
            # connection writes, so that read fails with a permission error.
            with shm.open("rb", buffering=0) as fh:
                head = fh.read(4)
            if _SHM_VERSION not in (
                int.from_bytes(head, "little"),
                int.from_bytes(head, "big"),
            ):
                return False
    return True


def inspect_database(path: str | os.PathLike[str]) -> DatabaseKind:
    """Classify ``path`` without modifying it.

    * ``missing``: nothing there (and no stray ``-wal`` / ``-shm`` files);
    * ``empty``: a zero-byte file or an SQLite database without any tables or marker;
    * ``board``: a database created by this project: its schema is exactly what migrations
      1..n create (tables, columns, triggers, indexes), with n the newest applied migration, and
      either the application id **and** the ``board_meta`` ownership row (n >= 2) or, for the
      first release, which predates both, no application id at all (n = 1);
    * ``foreign``: anything else, including look-alikes, extra unrelated tables, a marker on the
      wrong schema, and sidecar files that do not belong to a recognized main file.
    """
    p = Path(path)
    if not p.exists():
        stray = any(Path(f"{p}{s}").exists() for s in ("-wal", "-shm", "-journal"))
        return "foreign" if stray else "missing"
    if not p.is_file():
        return "foreign"
    if p.stat().st_size == 0:
        stray = any(
            Path(f"{p}{s}").stat().st_size for s in ("-wal", "-shm") if Path(f"{p}{s}").exists()
        )
        return "foreign" if stray else "empty"
    with p.open("rb") as fh:
        if fh.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
            return "foreign"
    if not _sidecars_belong(p):
        return "foreign"
    try:
        conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return "foreign"
    try:
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        tables = _user_tables(conn)
        if not tables:
            return "empty" if app_id == 0 else "foreign"
        if app_id not in (0, APPLICATION_ID) or "schema_migrations" not in tables:
            return "foreign"
        rows = conn.execute("SELECT version, name FROM schema_migrations ORDER BY version")
        applied = [(int(v), str(n)) for v, n in rows.fetchall()]
        known = [(v, n) for v, n, _ in load_migrations()]
        if not applied or applied != known[: len(applied)]:
            return "foreign"
        version = applied[-1][0]
        if app_id == APPLICATION_ID:
            if version < 2:
                return "foreign"
            owner = conn.execute(
                "SELECT value FROM board_meta WHERE key = 'schema_owner'"
            ).fetchone()
            if owner is None or owner[0] != BOARD_OWNER:
                return "foreign"
        elif version != 1:
            return "foreign"
        return "board" if _fingerprint(conn) == expected_fingerprint(version) else "foreign"
    except sqlite3.Error:
        return "foreign"
    finally:
        conn.close()


def has_board_markers(path: str | os.PathLike[str]) -> bool:
    """``path`` carries this project's application id **and** its ``board_meta`` owner row.

    Only such a file may ever be deleted or recreated (``--reset``); a first-release database
    has neither marker, so it can be migrated but never reset.
    """
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        if int(conn.execute("PRAGMA application_id").fetchone()[0]) != APPLICATION_ID:
            return False
        row = conn.execute("SELECT value FROM board_meta WHERE key = 'schema_owner'").fetchone()
        return row is not None and row[0] == BOARD_OWNER
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _split_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements (trigger bodies stay intact)."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            stmt = buffer.strip()
            if stmt and not all(
                part.strip().startswith("--") or not part.strip() for part in stmt.splitlines()
            ):
                statements.append(stmt)
            buffer = ""
    if buffer.strip() and not all(
        part.strip().startswith("--") or not part.strip() for part in buffer.splitlines()
    ):
        raise ValueError("migration script ends with an incomplete statement")
    return statements


def load_migrations() -> list[tuple[int, str, str]]:
    """Return ``(version, name, sql)`` for every bundled migration, in order."""
    folder = resources.files("dispatchboard.storage").joinpath("migrations")
    found: list[tuple[int, str, str]] = []
    for entry in folder.iterdir():
        name = entry.name
        if not name.endswith(".sql"):
            continue
        version_text, _, rest = name.partition("_")
        found.append((int(version_text), rest.removesuffix(".sql"), entry.read_text("utf-8")))
    found.sort()
    versions = [v for v, _, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"migration versions must be contiguous from 1, got {versions}")
    return found


def _row_to_task(row: sqlite3.Row) -> Task:
    keys = row.keys()
    review = row["review_state"] if "review_state" in keys else None
    method = row["review_method"] if "review_method" in keys else None
    return Task(
        id=row["id"],
        status=TaskStatus(row["status"]),
        title=row["title"],
        body=row["body"],
        revision=row["current_revision"],
        priority=row["priority"],
        labels=tuple(json.loads(row["labels"])),
        created_by=row["created_by"],
        created_at=from_iso(row["created_at"]),
        updated_at=from_iso(row["updated_at"]),
        generation=row["generation"],
        lease_owner=row["lease_owner"],
        lease_expires_at=from_iso(row["lease_expires_at"]) if row["lease_expires_at"] else None,
        generation_holder=row["generation_holder"],
        progress=row["progress"],
        claimed_revision=row["claimed_revision"] if "claimed_revision" in keys else None,
        claimed_sha256=row["claimed_sha256"] if "claimed_sha256" in keys else None,
        acceptance=row["acceptance"] if "acceptance" in keys else None,
        review_state=ReviewVerdict(review) if review else None,
        completion_event_id=row["completion_event_id"] if "completion_event_id" in keys else None,
        completed_revision=row["completed_revision"] if "completed_revision" in keys else None,
        completed_sha256=row["completed_sha256"] if "completed_sha256" in keys else None,
        review_method=ReviewMethod(method) if method else None,
        completion_attribution=row["completion_attribution"]
        if "completion_attribution" in keys
        else None,
        evidence_state=ReviewVerdict(row["evidence_state"])
        if "evidence_state" in keys and row["evidence_state"]
        else None,
    )


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        task_id=row["task_id"],
        ts=from_iso(row["ts"]),
        actor=row["actor"],
        type=EventType(row["type"]),
        data=json.loads(row["data"]),
    )


def _row_to_revision(row: sqlite3.Row) -> Revision:
    return Revision(
        task_id=row["task_id"],
        revision=row["revision"],
        title=row["title"],
        body=row["body"],
        sha256=row["sha256"],
        created_by=row["created_by"],
        created_at=from_iso(row["created_at"]),
    )


_TASK_SELECT = """
SELECT t.*, r.title AS title, r.body AS body
FROM tasks t
JOIN brief_revisions r ON r.task_id = t.id AND r.revision = t.current_revision
"""


class SqliteReadView:
    """Read queries on one connection. Inside :meth:`SqliteRepository.snapshot` they all run in
    the same read transaction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get_task(self, task_id: int) -> Task | None:
        row = self._conn.execute(_TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
        return _row_to_task(row) if row else None

    def list_tasks(self, flt: TaskFilter) -> tuple[list[Task], int]:
        where: list[str] = []
        params: list[Any] = []
        if flt.statuses:
            where.append(f"t.status IN ({','.join('?' for _ in flt.statuses)})")
            params.extend(s.value for s in flt.statuses)
        if flt.owner:
            where.append("t.lease_owner = ?")
            params.append(flt.owner)
        if flt.created_by:
            where.append("t.created_by = ?")
            params.append(flt.created_by)
        if flt.label:
            where.append("EXISTS (SELECT 1 FROM json_each(t.labels) WHERE value = ?)")
            params.append(flt.label)
        if flt.exclude_label:
            where.append("NOT EXISTS (SELECT 1 FROM json_each(t.labels) WHERE value = ?)")
            params.append(flt.exclude_label)
        if flt.query:
            escaped = flt.query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("r.title LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        order = {
            "updated": "t.updated_at DESC, t.id DESC",
            "queue": "t.priority DESC, t.id ASC",
            "id": "t.id ASC",
        }[flt.order]
        rows = self._conn.execute(
            _TASK_SELECT + clause + f" ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, flt.limit, flt.offset],
        ).fetchall()
        total = len(rows) + flt.offset
        if flt.with_total:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM tasks t JOIN brief_revisions r ON r.task_id = t.id"
                " AND r.revision = t.current_revision" + clause,
                params,
            ).fetchone()[0]
        return [_row_to_task(r) for r in rows], int(total)

    def get_revisions(
        self, task_id: int, *, after: int = 0, limit: int | None = None, newest: bool = False
    ) -> list[Revision]:
        sql = "SELECT * FROM brief_revisions WHERE task_id = ? AND revision > ?"
        params: list[Any] = [task_id, after]
        sql += " ORDER BY revision DESC" if newest else " ORDER BY revision"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        revisions = [_row_to_revision(r) for r in rows]
        return sorted(revisions, key=lambda r: r.revision) if newest else revisions

    def count_revisions(self, task_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM brief_revisions WHERE task_id = ?", (task_id,)
        ).fetchone()
        return int(row[0])

    def get_events(
        self,
        *,
        task_id: int | None = None,
        after_id: int = 0,
        before_id: int | None = None,
        limit: int | None = None,
        types: Sequence[EventType] = (),
        newest: bool = False,
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE id > ?"
        params: list[Any] = [after_id]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(before_id)
        if task_id is not None:
            sql += " AND task_id = ?"
            params.append(task_id)
        if types:
            sql += f" AND type IN ({','.join('?' for _ in types)})"
            params.extend(t.value for t in types)
        sql += " ORDER BY id DESC" if newest else " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        events = [_row_to_event(r) for r in rows]
        return events[::-1] if newest else events

    def count_events(self, task_id: int | None = None) -> int:
        if task_id is None:
            row = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE task_id = ?", (task_id,)
            ).fetchone()
        return int(row[0])

    def counts_by_status(self) -> dict[TaskStatus, int]:
        rows = self._conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall()
        counts = dict.fromkeys(TaskStatus, 0)
        for status, count in rows:
            counts[TaskStatus(status)] = int(count)
        return counts

    def max_event_id(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0])


class SqliteUnitOfWork(SqliteReadView):
    def __init__(self, conn: sqlite3.Connection, clock: Clock) -> None:
        super().__init__(conn)
        self._clock = clock
        self._now: datetime | None = None

    def now(self) -> datetime:
        # BEGIN IMMEDIATE already holds the database write lock when the body runs, so the
        # first reading of the clock is after the lock; later calls return the same instant.
        if self._now is None:
            self._now = self._clock.now()
        return self._now

    def insert_task(
        self,
        *,
        status: TaskStatus,
        priority: int,
        labels: Sequence[str],
        created_by: str,
        created_at: datetime,
        acceptance: str | None = None,
    ) -> int:
        stamp = to_iso(created_at)
        cur = self._conn.execute(
            "INSERT INTO tasks (status, priority, labels, created_by, created_at, updated_at,"
            " current_revision, acceptance) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
            (
                status.value,
                priority,
                json.dumps(list(labels)),
                created_by,
                stamp,
                stamp,
                acceptance,
            ),
        )
        if cur.lastrowid is None:  # pragma: no cover - sqlite always sets it for INSERT
            raise RuntimeError("insert did not return a row id")
        return cur.lastrowid

    def update_task(self, task: Task) -> None:
        self._conn.execute(
            "UPDATE tasks SET status = ?, priority = ?, labels = ?, updated_at = ?,"
            " current_revision = ?, generation = ?, lease_owner = ?, lease_expires_at = ?,"
            " generation_holder = ?, progress = ?, claimed_revision = ?, claimed_sha256 = ?,"
            " acceptance = ?, review_state = ?, completion_event_id = ?, completed_revision = ?,"
            " completed_sha256 = ?, review_method = ?, completion_attribution = ?,"
            " evidence_state = ? WHERE id = ?",
            (
                task.status.value,
                task.priority,
                json.dumps(list(task.labels)),
                to_iso(task.updated_at),
                task.revision,
                task.generation,
                task.lease_owner,
                to_iso(task.lease_expires_at) if task.lease_expires_at else None,
                task.generation_holder,
                task.progress,
                task.claimed_revision,
                task.claimed_sha256,
                task.acceptance,
                task.review_state.value if task.review_state else None,
                task.completion_event_id,
                task.completed_revision,
                task.completed_sha256,
                task.review_method.value if task.review_method else None,
                task.completion_attribution,
                task.evidence_state.value if task.evidence_state else None,
                task.id,
            ),
        )

    def insert_revision(self, revision: Revision) -> None:
        self._conn.execute(
            "INSERT INTO brief_revisions (task_id, revision, title, body, sha256, created_by,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                revision.task_id,
                revision.revision,
                revision.title,
                revision.body,
                revision.sha256,
                revision.created_by,
                to_iso(revision.created_at),
            ),
        )

    def append_event(
        self,
        task_id: int,
        ts: datetime,
        actor: str,
        type: EventType,
        data: Mapping[str, Any],
    ) -> Event:
        payload = json.dumps(dict(data), sort_keys=True, separators=(",", ":"))
        cur = self._conn.execute(
            "INSERT INTO events (task_id, ts, actor, type, data) VALUES (?, ?, ?, ?, ?)",
            (task_id, to_iso(ts), actor, type.value, payload),
        )
        if cur.lastrowid is None:  # pragma: no cover
            raise RuntimeError("insert did not return a row id")
        return Event(
            id=cur.lastrowid, task_id=task_id, ts=ts, actor=actor, type=type, data=dict(data)
        )

    def get_idempotency(self, actor: str, key: str) -> IdempotencyRecord | None:
        row = self._conn.execute(
            "SELECT * FROM idempotency_keys WHERE actor = ? AND key = ?", (actor, key)
        ).fetchone()
        if row is None:
            return None
        return IdempotencyRecord(
            actor=row["actor"],
            key=row["key"],
            operation=row["operation"],
            request_sha256=row["request_sha256"],
            task_id=int(row["task_id"]),
            generation=row["generation"],
            created_at=from_iso(row["created_at"]),
            outcome=json.loads(row["outcome"]) if row["outcome"] else None,
        )

    def put_idempotency(self, record: IdempotencyRecord) -> None:
        self._conn.execute(
            "INSERT INTO idempotency_keys (actor, key, operation, request_sha256, task_id,"
            " generation, created_at, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.actor,
                record.key,
                record.operation,
                record.request_sha256,
                record.task_id,
                record.generation,
                to_iso(record.created_at),
                json.dumps(dict(record.outcome), sort_keys=True)
                if record.outcome is not None
                else None,
            ),
        )

    def events_for(self, task_id: int) -> list[Event]:
        return self.get_events(task_id=task_id)


class SqliteRepository:
    """Repository backed by one SQLite database file (or ``:memory:`` for tests).

    Opening refuses files that are not dispatch board databases (see :func:`inspect_database`),
    so pointing the board at the wrong path never migrates or alters someone else's data.
    """

    def __init__(self, path: str | os.PathLike[str], *, migrate: bool = True) -> None:
        self.path = str(path)
        self._memory = self.path == MEMORY
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()
        self._memory_lock = threading.RLock()
        self._shared: sqlite3.Connection | None = None
        if not self._memory:
            kind = inspect_database(self.path)
            if kind == "foreign":
                raise ForeignDatabaseError(
                    f"{self.path} exists but is not a dispatch board database; refusing to open it"
                )
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        if migrate:
            try:
                self.migrate()
            except BaseException:
                # the caller never gets this object, so nobody else could close the connection
                # (and Windows refuses to move or delete a file that is still open)
                self.close()
                raise

    # -- connections -------------------------------------------------------------------------

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,  # we issue BEGIN IMMEDIATE / COMMIT ourselves
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys = ON")
            # REPLACE conflict resolution only fires delete triggers with recursive triggers on.
            conn.execute("PRAGMA recursive_triggers = ON")
            if conn.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:  # pragma: no cover
                raise RuntimeError("SQLite refused to enable recursive_triggers")
            if not self._memory:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            conn.close()  # not registered yet, so close() would never reach it
            raise
        with self._all_lock:
            self._all.append(conn)
        return conn

    def _conn(self) -> sqlite3.Connection:
        if self._memory:
            if self._shared is None:
                self._shared = self._open()
            return self._shared
        pid = os.getpid()
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None or getattr(self._local, "pid", None) != pid:
            conn = self._open()
            self._local.conn = conn
            self._local.pid = pid
        return conn

    def close(self) -> None:
        with self._all_lock:
            conns, self._all = self._all, []
        for conn in conns:
            with contextlib.suppress(sqlite3.Error):  # best effort
                conn.close()
        self._local = threading.local()
        self._shared = None

    # -- schema ------------------------------------------------------------------------------

    def migrate(self, target: int | None = None) -> int:
        """Apply pending migrations (up to ``target``). Safe to run from several processes.

        Every applied migration's file digest is recorded (from migration 0009 on) and compared
        with the bundled file first: an edited migration is refused, not re-run or trusted.
        """
        conn = self._conn()
        bundled = load_migrations()
        with self._memory_lock:
            conn.execute(_MIGRATIONS_TABLE)
            self._check_migration_digests(conn, bundled)
            applied = 0
            for version, name, sql in bundled:
                if target is not None and version > target:
                    break
                conn.execute("BEGIN IMMEDIATE")
                try:
                    done = conn.execute(
                        "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
                    ).fetchone()
                    if not done:
                        for statement in _split_statements(sql):
                            conn.execute(statement)
                        conn.execute(
                            "INSERT INTO schema_migrations (version, name, applied_at)"
                            " VALUES (?, ?, ?)",
                            (version, name, to_iso(SystemClock().now())),
                        )
                        applied += 1
                    if _has_digest_column(conn):
                        # this migration, and every earlier one applied before digests existed
                        for number, _, text in bundled[:version]:
                            conn.execute(
                                "UPDATE schema_migrations SET sha256 = ?"
                                " WHERE version = ? AND sha256 IS NULL",
                                (migration_sha256(text), number),
                            )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            return applied

    @staticmethod
    def _check_migration_digests(
        conn: sqlite3.Connection, bundled: list[tuple[int, str, str]]
    ) -> None:
        files = {version: migration_sha256(sql) for version, _, sql in bundled}
        for version, variants in KNOWN_MIGRATION_VARIANTS.items():
            if version in files and files[version] not in variants:
                raise MigrationChecksumError(
                    f"the bundled migration {version} has sha256 {files[version]}, which is not"
                    " one of its released versions; refusing to open this board (a released"
                    " migration must never be edited)"
                )
        if not _has_digest_column(conn):
            return
        for version, recorded in conn.execute(
            "SELECT version, sha256 FROM schema_migrations WHERE sha256 IS NOT NULL"
        ).fetchall():
            allowed = KNOWN_MIGRATION_VARIANTS.get(int(version), frozenset()) | {
                files.get(int(version), "")
            }
            if recorded not in allowed:
                raise MigrationChecksumError(
                    f"migration {version} was applied from a file with sha256 {recorded}, which"
                    " is not the bundled one; refusing to open this board (a released migration"
                    " must never be edited)"
                )

    def migration_digests(self) -> dict[int, str | None]:
        with self.snapshot() as view:
            if not _has_digest_column(view._conn):
                return {}
            rows = view._conn.execute("SELECT version, sha256 FROM schema_migrations").fetchall()
        return {int(v): s for v, s in rows}

    def schema_version(self) -> int:
        with self.snapshot() as view:
            row = view._conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            return int(row[0])

    def event_formats(self) -> EventFormats:
        """Where the first and second release's event formats end (see migration 0007)."""
        with self.snapshot() as view:
            rows = view._conn.execute(
                "SELECT key, value FROM board_meta WHERE key IN"
                " ('events_format1_through', 'events_format2_through')"
            ).fetchall()
        found = {str(k): int(v) for k, v in rows}
        return EventFormats(
            found.get("events_format1_through", 0), found.get("events_format2_through", 0)
        )

    # -- writes ------------------------------------------------------------------------------

    @contextmanager
    def transaction(self, clock: Clock | None = None) -> Iterator[SqliteUnitOfWork]:
        with self._memory_lock if self._memory else _nullcontext():
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield SqliteUnitOfWork(conn, clock or SystemClock())
            except BaseException:
                if conn.in_transaction:  # SQLite may already have rolled back (I/O error, ...)
                    conn.execute("ROLLBACK")
                raise
            try:
                conn.execute("COMMIT")
            except sqlite3.Error:
                # e.g. a deferred foreign key failed: the transaction is still open.
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # -- reads -------------------------------------------------------------------------------

    @contextmanager
    def snapshot(self) -> Iterator[SqliteReadView]:
        """A read transaction: every query inside sees the same committed state (WAL snapshot)."""
        with self._memory_lock if self._memory else _nullcontext():
            conn = self._conn()
            if _in_transaction(conn):  # nested inside another snapshot on this thread
                yield SqliteReadView(conn)
                return
            conn.execute("BEGIN")
            try:
                yield SqliteReadView(conn)
            finally:
                if _in_transaction(conn):
                    conn.execute("COMMIT")

    def get_task(self, task_id: int) -> Task | None:
        with self.snapshot() as view:
            return view.get_task(task_id)

    def list_tasks(self, flt: TaskFilter) -> tuple[list[Task], int]:
        with self.snapshot() as view:
            return view.list_tasks(flt)

    def get_revisions(self, task_id: int) -> list[Revision]:
        with self.snapshot() as view:
            return view.get_revisions(task_id)

    def get_events(
        self,
        *,
        task_id: int | None = None,
        after_id: int = 0,
        limit: int | None = None,
        types: Sequence[EventType] = (),
    ) -> list[Event]:
        with self.snapshot() as view:
            return view.get_events(task_id=task_id, after_id=after_id, limit=limit, types=types)

    def iter_events(self, batch_size: int = 5000) -> Iterator[Event]:
        # Ids are assigned under the write lock, in commit order, so reading by id in batches
        # always yields a consistent prefix of the log.
        after = 0
        while True:
            batch = self.get_events(after_id=after, limit=batch_size)
            if not batch:
                return
            yield from batch
            after = batch[-1].id

    def expired_lease_task_ids(self, now: datetime, limit: int = 100) -> list[int]:
        return [task_id for _, task_id in self.expired_leases(now, limit=limit)]

    def expired_leases(
        self, now: datetime, *, limit: int = 100, after: tuple[str, int] | None = None
    ) -> list[tuple[str, int]]:
        """``(deadline, task id)`` of expired leases in that order, strictly after ``after``.

        The cursor lets a scan move past tasks it could not process instead of selecting the
        same earliest rows again and again.
        """
        sql = (
            "SELECT lease_expires_at, id FROM tasks"
            " WHERE lease_owner IS NOT NULL AND lease_expires_at <= ?"
        )
        params: list[Any] = [to_iso(now)]
        if after is not None:
            sql += " AND (lease_expires_at > ? OR (lease_expires_at = ? AND id > ?))"
            params += [after[0], after[0], after[1]]
        sql += " ORDER BY lease_expires_at, id LIMIT ?"
        params.append(limit)
        with self.snapshot() as view:
            rows = view._conn.execute(sql, params).fetchall()
        return [(str(r[0]), int(r[1])) for r in rows]

    def counts_by_status(self) -> dict[TaskStatus, int]:
        with self.snapshot() as view:
            return view.counts_by_status()

    def max_event_id(self) -> int:
        with self.snapshot() as view:
            return view.max_event_id()

    def raw_connection(self) -> sqlite3.Connection:
        """Escape hatch for tests and diagnostics (e.g. proving the triggers work)."""
        return self._conn()


def _has_digest_column(conn: sqlite3.Connection) -> bool:
    return any(
        str(row[1]) == "sha256" for row in conn.execute("PRAGMA table_info(schema_migrations)")
    )


def _in_transaction(conn: sqlite3.Connection) -> bool:

    return conn.in_transaction


@contextmanager
def _nullcontext() -> Iterator[None]:
    yield
