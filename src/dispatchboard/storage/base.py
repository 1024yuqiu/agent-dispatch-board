"""Repository interface used by the domain service.

The domain service owns all business rules. A repository only provides:

* :meth:`Repository.transaction`, a write transaction that is serialized against every other
  writer of the same task, in every process, and
* :meth:`Repository.snapshot`, a read view in which every query sees the same committed state.

Lock first, then read the clock
-------------------------------
Lease decisions compare "now" with an expiry time, so "now" must be taken *after* the writer
holds whatever lock serializes it. That ordering is part of this contract, not a habit of the
caller: :meth:`UnitOfWork.now` returns one timestamp per unit of work, taken after every lock
the unit of work holds at the time of the first call.

* SQLite: ``BEGIN IMMEDIATE`` takes the database write lock before the transaction body runs,
  so the timestamp is taken after it.
* A row-locking database (PostgreSQL): :meth:`UnitOfWork.get_task` runs
  ``SELECT ... FOR UPDATE``, and :meth:`UnitOfWork.now` must be first called after it, using
  ``clock_timestamp()`` (``now()`` is the transaction *start* time, which can be stale after a
  lock wait) or the injected clock.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ..clock import Clock
from ..models import Event, EventFormats, EventType, Revision, Task, TaskFilter, TaskStatus


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    actor: str
    key: str
    operation: str
    request_sha256: str
    task_id: int
    generation: int | None
    created_at: datetime
    # every field of the task right after the change (``models.task_record``); None for records
    # written before outcomes were stored
    outcome: Mapping[str, Any] | None = None


class ReadView(Protocol):
    """Queries that all observe one consistent, committed state."""

    def get_task(self, task_id: int) -> Task | None: ...

    def list_tasks(self, flt: TaskFilter) -> tuple[list[Task], int]: ...

    def get_revisions(
        self, task_id: int, *, after: int = 0, limit: int | None = None, newest: bool = False
    ) -> list[Revision]: ...

    def count_revisions(self, task_id: int) -> int: ...

    def get_events(
        self,
        *,
        task_id: int | None = None,
        after_id: int = 0,
        before_id: int | None = None,
        limit: int | None = None,
        types: Sequence[EventType] = (),
        newest: bool = False,
    ) -> list[Event]: ...

    def count_events(self, task_id: int | None = None) -> int: ...

    def counts_by_status(self) -> dict[TaskStatus, int]: ...

    def max_event_id(self) -> int: ...


class UnitOfWork(Protocol):
    """Operations available inside one serialized write transaction."""

    def now(self) -> datetime:
        """The timestamp of this unit of work, taken after its locks are held (see above)."""
        ...

    def get_task(self, task_id: int) -> Task | None: ...

    def insert_task(
        self,
        *,
        status: TaskStatus,
        priority: int,
        labels: Sequence[str],
        created_by: str,
        created_at: datetime,
        acceptance: str | None = None,
    ) -> int: ...

    def update_task(self, task: Task) -> None: ...

    def insert_revision(self, revision: Revision) -> None: ...

    def append_event(
        self,
        task_id: int,
        ts: datetime,
        actor: str,
        type: EventType,
        data: Mapping[str, Any],
    ) -> Event: ...

    def get_idempotency(self, actor: str, key: str) -> IdempotencyRecord | None: ...

    def put_idempotency(self, record: IdempotencyRecord) -> None: ...

    def events_for(self, task_id: int) -> list[Event]: ...


class Repository(Protocol):
    def transaction(self, clock: Clock | None = None) -> AbstractContextManager[UnitOfWork]: ...

    def snapshot(self) -> AbstractContextManager[ReadView]: ...

    def get_task(self, task_id: int) -> Task | None: ...

    def list_tasks(self, flt: TaskFilter) -> tuple[list[Task], int]: ...

    def get_revisions(self, task_id: int) -> list[Revision]: ...

    def get_events(
        self,
        *,
        task_id: int | None = None,
        after_id: int = 0,
        limit: int | None = None,
        types: Sequence[EventType] = (),
    ) -> list[Event]: ...

    def iter_events(self, batch_size: int = 5000) -> Iterator[Event]: ...

    def expired_lease_task_ids(self, now: datetime, limit: int = 100) -> list[int]: ...

    def expired_leases(
        self, now: datetime, *, limit: int = 100, after: tuple[str, int] | None = None
    ) -> list[tuple[str, int]]:
        """``(deadline, task id)`` of expired leases ordered by both, strictly after ``after``."""
        ...

    def counts_by_status(self) -> dict[TaskStatus, int]: ...

    def max_event_id(self) -> int: ...

    def schema_version(self) -> int: ...

    def event_formats(self) -> EventFormats:
        """Where each historical event format ends in this log (see :class:`EventFormats`)."""
        ...

    def close(self) -> None: ...
