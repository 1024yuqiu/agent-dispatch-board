"""The domain service: every rule about tasks, briefs, leases and fencing lives here.

All writes go through :meth:`DispatchService._write_task` (or :meth:`DispatchService._write`),
which runs one serialized repository transaction and takes its timestamp from the unit of work,
*after* the lock is held (see :mod:`dispatchboard.storage.base`).

Rejections (``claim_rejected``, ``fence_rejected``) are part of the audit trail: the rejection
event is committed first, then the error is raised to the caller.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from . import acceptance as acceptance_mod
from .clock import Clock, SystemClock, to_iso
from .errors import (
    CheckMismatch,
    ClaimRejected,
    CompletionConflict,
    DomainError,
    FenceRejected,
    Forbidden,
    GenerationConflict,
    IdempotencyKeyReused,
    InvalidTransition,
    NotFound,
    PreconditionRequired,
    RevisionConflict,
    StaleRevision,
    ValidationFailed,
)
from .models import (
    RECORDED,
    SYSTEM_ACTOR,
    TERMINAL_STATUSES,
    Actor,
    Event,
    EventType,
    ExpiryPolicy,
    ReviewVerdict,
    Revision,
    Task,
    TaskFilter,
    TaskStatus,
    brief_sha256,
    normalize_text,
    task_from_record,
    task_record,
    validate_agent_name,
)
from .storage.base import IdempotencyRecord, Repository, UnitOfWork

log = logging.getLogger("dispatchboard.service")

MAX_TITLE = 200
MAX_BODY = 50_000
MAX_MESSAGE = 4_000
MAX_LABELS = 12
MAX_PAGE = 500
INT64_MAX = 2**63 - 1
LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9:_.-]{0,31}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")

WORKER_STATUS_TARGETS = frozenset(
    {TaskStatus.RUNNING, TaskStatus.BLOCKED, TaskStatus.DONE, TaskStatus.FAILED}
)
_ALLOWED_REPORT_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.RUNNING: frozenset({TaskStatus.BLOCKED, TaskStatus.DONE, TaskStatus.FAILED}),
    TaskStatus.BLOCKED: frozenset({TaskStatus.RUNNING, TaskStatus.DONE, TaskStatus.FAILED}),
}
_REOPENABLE = frozenset({TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.BLOCKED})
FenceMode = Literal["lease", "holder", "comment"]


@dataclass(frozen=True, slots=True)
class TaskDetail:
    """A task with a page of its history, all read from one snapshot."""

    task: Task
    revisions: list[Revision]
    revisions_total: int
    events: list[Event]
    events_total: int
    cursor: int  # newest event id in the whole log at the time of the snapshot


@dataclass(frozen=True, slots=True)
class BoardColumn:
    status: TaskStatus
    tasks: list[Task]
    total: int


@dataclass(frozen=True, slots=True)
class BoardSnapshot:
    counts: dict[TaskStatus, int]
    columns: list[BoardColumn]
    cursor: int


@dataclass(frozen=True, slots=True)
class Outcome:
    """The result of a write that may have been an idempotent replay.

    ``task`` is the outcome of *this* request: on a replay, the task exactly as the original
    request left it (owner, generation, revision, deadline, verdict). ``current`` is the task as
    it is now, only on a replay; it may differ because later requests changed it.
    """

    task: Task
    replayed: bool = False
    current: Task | None = None
    recorded_at: datetime | None = None
    # False for a key recorded before outcomes were stored: ``task`` is then the current task,
    # not the original outcome, and must not be presented as one
    original_available: bool = True


def _request_digest(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class DispatchService:
    # Generation fencing. Only the isolated comparison harness in ``dispatchboard.sim.compare``
    # turns this off, on its own private in-memory database; no setting, environment variable,
    # API call or CLI flag of the board can reach it.
    _fencing_enabled = True

    def __init__(
        self,
        repo: Repository,
        clock: Clock | None = None,
        *,
        expiry_policy: ExpiryPolicy = ExpiryPolicy.REQUEUE,
        default_ttl: float = 300.0,
        min_ttl: float = 1.0,
        max_ttl: float = 86_400.0,
    ) -> None:
        if not min_ttl <= default_ttl <= max_ttl:
            raise ValueError("default_ttl must lie between min_ttl and max_ttl")
        self.repo = repo
        self.clock: Clock = clock or SystemClock()
        self.expiry_policy = ExpiryPolicy(expiry_policy)
        self.default_ttl = default_ttl
        self.min_ttl = min_ttl
        self.max_ttl = max_ttl
        self._reaper_lock = threading.Lock()
        self._reaper_passes = 0
        self._reaper_failures_total = 0
        self._reaper_failing: dict[int, int] = {}
        # where the previous pass stopped, so the next one continues there (and wraps)
        self._reaper_cursor: tuple[str, int] | None = None
        # task id -> the first pass in which a persistently failing task is tried again
        self._reaper_retry_at: dict[int, int] = {}

    # ------------------------------------------------------------------------------------
    # plumbing

    def _write(self, fn: Callable[[UnitOfWork, datetime], Task | DomainError]) -> Task:
        with self.repo.transaction(self.clock) as uow:
            outcome = fn(uow, uow.now())
        if isinstance(outcome, DomainError):
            raise outcome
        return outcome

    def _write_task(
        self, task_id: int, fn: Callable[[UnitOfWork, Task, datetime], Task | DomainError]
    ) -> Task:
        """Load (and, on a row-locking store, lock) the task, *then* take the timestamp."""
        with self.repo.transaction(self.clock) as uow:
            task = self._load(uow, task_id)
            outcome = fn(uow, task, uow.now())
        if isinstance(outcome, DomainError):
            raise outcome
        return outcome

    @staticmethod
    def _load(uow: UnitOfWork, task_id: int) -> Task:
        task = uow.get_task(task_id)
        if task is None:
            raise NotFound(f"task {task_id} does not exist", task_id=task_id)
        return task

    def _observe_expiry(self, uow: UnitOfWork, task: Task, now: datetime, observer: str) -> Task:
        """Record ``lease_expired`` exactly once per lease and apply the expiry policy.

        Clearing the lease columns in the same transaction is what makes the event
        exactly-once: the next observer no longer sees an expired lease.
        """
        if not task.lease_expired(now):
            return task
        assert task.lease_expires_at is not None
        uow.append_event(
            task.id,
            now,
            SYSTEM_ACTOR,
            EventType.LEASE_EXPIRED,
            {
                "holder": task.lease_owner,
                "generation": task.generation,
                "expired_at": to_iso(task.lease_expires_at),
                "observed_by": observer,
                "policy": self.expiry_policy.value,
            },
        )
        status = task.status
        if status is TaskStatus.RUNNING:
            status = (
                TaskStatus.QUEUED
                if self.expiry_policy is ExpiryPolicy.REQUEUE
                else TaskStatus.BLOCKED
            )
            uow.append_event(
                task.id,
                now,
                SYSTEM_ACTOR,
                EventType.STATUS,
                {
                    "from": task.status.value,
                    "to": status.value,
                    "cause": "lease_expired",
                    "generation": task.generation,
                },
            )
        task = replace(task, status=status, lease_owner=None, lease_expires_at=None, updated_at=now)
        uow.update_task(task)
        return task

    def _fence_reason(
        self, task: Task, actor: Actor, presented: int | None, now: datetime, *, mode: FenceMode
    ) -> str | None:
        """Return why a write must be fenced, or ``None`` if it may proceed.

        With a live lease every write needs the holder's current generation. Without one:

        * ``lease``: status, renew, release and progress need a live lease, so they are fenced;
        * ``holder``: artifacts are accepted only from the holder of the newest generation
          (a late report from an agent whose lease lapsed and nobody took over);
        * ``comment``: notes are accepted with no generation (a comment), or as ``holder``.
        """
        if not self._fencing_enabled:
            return None
        if task.lease_live(now):
            if presented is None:
                return "missing_generation"
            if presented != task.generation:
                return "stale_generation"
            if task.lease_owner != actor.name:
                return "not_lease_holder"
            return None
        if presented is not None and presented != task.generation:
            return "stale_generation"
        if mode == "lease":
            if presented is not None and task.generation_holder == actor.name:
                return "lease_expired"
            return "no_lease"
        if presented is None:
            return None if mode == "comment" else "missing_generation"
        if task.generation_holder != actor.name:
            return "not_lease_holder"
        return None

    @staticmethod
    def _fence_reject(
        uow: UnitOfWork,
        task: Task,
        actor: Actor,
        now: datetime,
        *,
        op: str,
        reason: str,
        presented: int | None,
    ) -> FenceRejected:
        live = task.lease_live(now)
        uow.append_event(
            task.id,
            now,
            actor.name,
            EventType.FENCE_REJECTED,
            {
                "op": op,
                "reason": reason,
                "presented_generation": presented,
                "current_generation": task.generation,
                "holder": task.lease_owner if live else None,
                "lease_live": live,
            },
        )
        return FenceRejected(
            f"{op} on task {task.id} fenced: {reason.replace('_', ' ')}"
            f" (presented generation {presented}, current {task.generation})",
            task_id=task.id,
            reason=reason,
            presented_generation=presented,
            current_generation=task.generation,
            holder=task.lease_owner if live else None,
        )

    @staticmethod
    def _revision_reject(
        uow: UnitOfWork,
        task: Task,
        actor: Actor,
        now: datetime,
        *,
        op: str,
        generation: int | None,
        presented_revision: int | None,
    ) -> StaleRevision:
        uow.append_event(
            task.id,
            now,
            actor.name,
            EventType.FENCE_REJECTED,
            {
                "op": op,
                "reason": "stale_revision",
                "presented_generation": generation,
                "current_generation": task.generation,
                "holder": task.lease_owner,
                "lease_live": True,
                "presented_revision": presented_revision,
                "claimed_revision": task.claimed_revision,
                "current_revision": task.revision,
            },
        )
        if op == "status:failed":
            detail = (
                f"{op} on task {task.id} rejected: a failure names the revision your grant is"
                f" bound to ({task.claimed_revision}), not {presented_revision}"
            )
        else:
            detail = (
                f"{op} on task {task.id} rejected: the brief is at revision {task.revision} but"
                f" your grant is bound to revision {task.claimed_revision}; read the brief and"
                " acknowledge it first"
            )
        return StaleRevision(
            detail,
            task_id=task.id,
            reason="stale_revision",
            presented_revision=presented_revision,
            claimed_revision=task.claimed_revision,
            current_revision=task.revision,
        )

    def _ttl(self, ttl: float | None) -> float:
        value = self.default_ttl if ttl is None else float(ttl)
        if not self.min_ttl <= value <= self.max_ttl:
            raise ValidationFailed(
                f"ttl_seconds must be between {self.min_ttl:g} and {self.max_ttl:g}",
                field="ttl_seconds",
            )
        return value

    @staticmethod
    def _require_manager(actor: Actor, what: str) -> None:
        if not actor.is_manager:
            raise Forbidden(f"only managers may {what}", role=actor.role.value)

    @staticmethod
    def _validate_brief(title: str, body: str) -> tuple[str, str]:
        title = normalize_text(title).strip()
        body = normalize_text(body)
        if not title:
            raise ValidationFailed("title must not be empty", field="title")
        if "\n" in title:
            raise ValidationFailed("title must be a single line", field="title")
        if len(title) > MAX_TITLE:
            raise ValidationFailed(f"title is longer than {MAX_TITLE} characters", field="title")
        if len(body) > MAX_BODY:
            raise ValidationFailed(f"body is longer than {MAX_BODY} characters", field="body")
        return title, body

    @staticmethod
    def _validate_labels(labels: Sequence[str]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for label in labels:
            label = label.strip().lower()
            if not LABEL_RE.fullmatch(label):
                raise ValidationFailed(f"invalid label {label!r}", field="labels")
            if label not in cleaned:
                cleaned.append(label)
        if len(cleaned) > MAX_LABELS:
            raise ValidationFailed(f"at most {MAX_LABELS} labels", field="labels")
        return tuple(cleaned)

    @staticmethod
    def _message(text: str | None, field: str = "message") -> str | None:
        if text is None:
            return None
        text = normalize_text(text)
        if len(text) > MAX_MESSAGE:
            raise ValidationFailed(f"{field} is longer than {MAX_MESSAGE} characters", field=field)
        return text

    @staticmethod
    def _idempotency_key(key: str | None) -> str | None:
        if key is None:
            return None
        if not IDEMPOTENCY_KEY_RE.fullmatch(key):
            raise ValidationFailed(
                "Idempotency-Key must be 1-200 characters of letters, digits, '.', '_', ':', '-'",
                field="Idempotency-Key",
            )
        return key

    @staticmethod
    def _replay(
        uow: UnitOfWork, actor: Actor, key: str | None, operation: str, digest: str
    ) -> Outcome | None:
        """The recorded outcome of an earlier request with this key, if there is one."""
        if key is None:
            return None
        record = uow.get_idempotency(actor.name, key)
        if record is None:
            return None
        if record.operation != operation or record.request_sha256 != digest:
            raise IdempotencyKeyReused(
                f"Idempotency-Key {key!r} was already used for a different request",
                operation=record.operation,
                task_id=record.task_id,
            )
        current = DispatchService._load(uow, record.task_id)
        if not record.outcome:  # recorded before outcomes were stored: there is no original
            return Outcome(current, True, current, record.created_at, original_available=False)
        return Outcome(task_from_record(dict(record.outcome)), True, current, record.created_at)

    @staticmethod
    def _remember(
        uow: UnitOfWork,
        actor: Actor,
        key: str | None,
        operation: str,
        digest: str,
        task: Task,
        now: datetime,
    ) -> None:
        if key is not None:
            uow.put_idempotency(
                IdempotencyRecord(
                    actor.name,
                    key,
                    operation,
                    digest,
                    task.id,
                    task.generation,
                    now,
                    task_record(task),
                )
            )

    def _keyed(
        self,
        task_id: int,
        actor: Actor,
        key: str | None,
        operation: str,
        payload: dict[str, Any],
        fn: Callable[[UnitOfWork, Task, datetime], Task | DomainError],
    ) -> Outcome:
        """Run ``fn`` on the task once per idempotency key; a repeat returns the first outcome.

        The key, the request digest and the outcome are written in the same transaction as the
        change. A recorded rejection (fenced, stale revision) is not an outcome: a retry of it
        runs again.
        """
        key = self._idempotency_key(key)
        digest = _request_digest({"task_id": task_id, **payload})
        replayed: list[Outcome] = []

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            previous = self._replay(uow, actor, key, operation, digest)
            if previous is not None:
                replayed.append(previous)
                return task
            result = fn(uow, task, now)
            if not isinstance(result, DomainError):
                self._remember(uow, actor, key, operation, digest, result, now)
            return result

        task = self._write_task(task_id, op)
        return replayed[0] if replayed else Outcome(task)

    # ------------------------------------------------------------------------------------
    # briefs

    def create_task(
        self,
        actor: Actor,
        title: str,
        body: str,
        *,
        priority: int = 0,
        labels: Sequence[str] = (),
        acceptance: str | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        """Create a task and revision 1 of its brief in one transaction (fail-closed)."""
        return self.create_task_idempotent(
            actor,
            title,
            body,
            priority=priority,
            labels=labels,
            acceptance=acceptance,
            idempotency_key=idempotency_key,
        ).task

    def create_task_idempotent(
        self,
        actor: Actor,
        title: str,
        body: str,
        *,
        priority: int = 0,
        labels: Sequence[str] = (),
        acceptance: str | None = None,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """Like :meth:`create_task`, with the replay information."""
        self._require_manager(actor, "create tasks")
        title, body = self._validate_brief(title, body)
        clean_labels = self._validate_labels(labels)
        if not -1000 <= priority <= 1000:
            raise ValidationFailed("priority must be between -1000 and 1000", field="priority")
        try:
            requirement = acceptance_mod.validate_acceptance(acceptance)
        except ValueError as exc:
            raise ValidationFailed(str(exc), field="acceptance") from exc
        key = self._idempotency_key(idempotency_key)
        digest = _request_digest(
            {
                "title": title,
                "body": body,
                "priority": priority,
                "labels": list(clean_labels),
                "acceptance": requirement,
            }
        )
        replayed: list[Outcome] = []

        def op(uow: UnitOfWork, now: datetime) -> Task:
            previous = self._replay(uow, actor, key, "create", digest)
            if previous is not None:
                replayed.append(previous)
                return previous.task
            task_id = uow.insert_task(
                status=TaskStatus.QUEUED,
                priority=priority,
                labels=clean_labels,
                created_by=actor.name,
                created_at=now,
                acceptance=requirement,
            )
            sha = brief_sha256(title, body)
            uow.insert_revision(Revision(task_id, 1, title, body, sha, actor.name, now))
            data: dict[str, Any] = {
                "revision": 1,
                "sha256": sha,
                "title": title,
                "priority": priority,
                "labels": list(clean_labels),
            }
            if requirement is not None:
                data["acceptance"] = requirement
            uow.append_event(task_id, now, actor.name, EventType.CREATED, data)
            task = self._load(uow, task_id)
            self._remember(uow, actor, key, "create", digest, task, now)
            return task

        task = self._write(op)
        return replayed[0] if replayed else Outcome(task)

    def revise_task(
        self,
        actor: Actor,
        task_id: int,
        title: str,
        body: str,
        *,
        expected_revision: int,
        reopen: bool = False,
        expected_completion: int | None = None,
        expected_generation: int | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        """See :meth:`revise_task_idempotent`."""
        return self.revise_task_idempotent(
            actor,
            task_id,
            title,
            body,
            expected_revision=expected_revision,
            reopen=reopen,
            expected_completion=expected_completion,
            expected_generation=expected_generation,
            idempotency_key=idempotency_key,
        ).task

    def revise_task_idempotent(
        self,
        actor: Actor,
        task_id: int,
        title: str,
        body: str,
        *,
        expected_revision: int,
        reopen: bool = False,
        expected_completion: int | None = None,
        expected_generation: int | None = None,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """Append brief revision n+1 on top of ``expected_revision`` (optimistic concurrency).

        With ``reopen`` a done/failed/blocked task is requeued; a queued task that still has a
        holder of its newest generation (its lease expired and was requeued) has that holder
        revoked. Either way the previous holder's generation stops working and progress resets.

        Reopening is guarded against retries that arrive after the task moved on:

        * a done or failed task must name the completion it reopens (``expected_completion``);
        * unfinished work (blocked, or queued with a revocable holder) must name the grant
          generation it revokes (``expected_generation``);
        * whenever either is supplied it is checked first, whatever the task's status, so a
          retried reopen of completion 4 cannot revoke a later grant that has no completion.
        """
        self._require_manager(actor, "revise briefs")
        title, body = self._validate_brief(title, body)

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task:
            if expected_completion is not None:
                self._check_completion(task, expected_completion, "reopen")
            if expected_generation is not None:
                self._check_generation(task, expected_generation)
            task = self._observe_expiry(uow, task, now, actor.name)
            if task.revision != expected_revision:
                raise RevisionConflict(
                    f"task {task.id} is at revision {task.revision}, not {expected_revision};"
                    " reload the brief and apply your change again",
                    task_id=task.id,
                    current_revision=task.revision,
                    expected_revision=expected_revision,
                )
            sha = brief_sha256(title, body)
            changed = sha != brief_sha256(task.title, task.body)
            if reopen and task.status is TaskStatus.RUNNING:
                raise InvalidTransition(
                    "a running task cannot be reopened; force a takeover instead",
                    task_id=task.id,
                    task_status=task.status.value,
                )
            reopenable = task.status in _REOPENABLE or (
                task.status is TaskStatus.QUEUED
                and (task.generation_holder is not None or task.progress is not None)
            )
            if not changed and not (reopen and reopenable):
                raise ValidationFailed("nothing to do: the brief is unchanged", task_id=task.id)
            if changed and not reopen and task.status in TERMINAL_STATUSES:
                # A finished task's brief is what its completion was reported against; changing
                # it in place would re-attach that completion (and its verdict) to a new brief.
                raise InvalidTransition(
                    f"task {task.id} is {task.status.value}: its brief changes only together"
                    " with an explicit reopen",
                    task_id=task.id,
                    task_status=task.status.value,
                )
            if reopen and task.status in TERMINAL_STATUSES:
                self._check_completion(task, expected_completion, "reopen")
            elif reopen and reopenable and expected_generation is None:
                raise PreconditionRequired(
                    f"name the grant you revoke (expected_generation: the task's generation,"
                    f" now {task.generation})",
                    field="expected_generation",
                    generation=task.generation,
                )
            if changed:
                number = task.revision + 1
                uow.insert_revision(Revision(task.id, number, title, body, sha, actor.name, now))
                data: dict[str, Any] = {
                    "revision": number,
                    "previous_revision": task.revision,
                    "sha256": sha,
                    "title": title,
                }
                if task.lease_live(now):
                    # The holder keeps its lease but must acknowledge the new revision before
                    # its completion is accepted.
                    data["holder"] = task.lease_owner
                    data["generation"] = task.generation
                    data["holder_must_ack"] = True
                uow.append_event(task.id, now, actor.name, EventType.REVISED, data)
                task = replace(task, revision=number, title=title, body=body, updated_at=now)
            if reopen and reopenable:
                task = self._reopen(uow, task, actor, now, cause="reopen")
            uow.update_task(task)
            return task

        payload = {
            "title": title,
            "body": body,
            "expected_revision": expected_revision,
            "reopen": reopen,
            "expected_completion": expected_completion,
        }
        if expected_generation is not None:
            payload["expected_generation"] = expected_generation
        return self._keyed(task_id, actor, idempotency_key, "revise", payload, op)

    @staticmethod
    def _reopen(uow: UnitOfWork, task: Task, actor: Actor, now: datetime, *, cause: str) -> Task:
        """Requeue a task and revoke the holder of its newest generation (events included)."""
        if task.lease_owner is not None:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.RELEASED,
                {"generation": task.generation, "reason": "reopened"},
            )
        if task.generation_holder is not None:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.REVOKED,
                {
                    "generation": task.generation,
                    "holder": task.generation_holder,
                    "reason": cause,
                    "progress_reset": task.progress,
                },
            )
        if task.status is not TaskStatus.QUEUED:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.STATUS,
                {"from": task.status.value, "to": TaskStatus.QUEUED.value, "cause": cause},
            )
        return replace(
            task,
            status=TaskStatus.QUEUED,
            lease_owner=None,
            lease_expires_at=None,
            generation_holder=None,
            progress=None,
            claimed_revision=None,
            claimed_sha256=None,
            review_state=None,
            review_method=None,
            completion_event_id=None,
            completed_revision=None,
            completed_sha256=None,
            completion_attribution=None,
            evidence_state=None,
            updated_at=now,
        )

    # ------------------------------------------------------------------------------------
    # leases

    def claim(
        self,
        actor: Actor,
        task_id: int,
        *,
        ttl_seconds: float | None = None,
        force: bool = False,
        expected_completion: int | None = None,
    ) -> Task:
        """Atomically take the lease on a task, bumping its generation (fencing token).

        The grant is bound to the brief revision current at this moment. A forced claim of a
        task whose completion was accepted must name that completion (``expected_completion``).
        """
        ttl = self._ttl(ttl_seconds)
        if force:
            self._require_manager(actor, "force-claim finished tasks")
        elif expected_completion is not None:
            raise ValidationFailed(
                "expected_completion is only for forced claims", field="expected_completion"
            )

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            if force:
                self._check_displacement(task, expected_completion)
            task = self._observe_expiry(uow, task, now, actor.name)
            reason: str | None = None
            if task.lease_live(now):
                reason = "held_by_you" if task.lease_owner == actor.name else "held_by_other"
            elif task.status in TERMINAL_STATUSES and not force:
                reason = "terminal_status"
            if reason is not None:
                live = task.lease_live(now)
                uow.append_event(
                    task.id,
                    now,
                    actor.name,
                    EventType.CLAIM_REJECTED,
                    {
                        "reason": reason,
                        "status": task.status.value,
                        "holder": task.lease_owner if live else None,
                        "holder_generation": task.generation if live else None,
                        "expires_at": to_iso(task.lease_expires_at)
                        if live and task.lease_expires_at
                        else None,
                    },
                )
                return ClaimRejected(
                    f"task {task.id} cannot be claimed: {reason.replace('_', ' ')}",
                    task_id=task.id,
                    reason=reason,
                    holder=task.lease_owner if live else None,
                    task_status=task.status.value,
                )
            return self._grant(uow, task, actor, actor.name, now, ttl, forced=force)

        return self._write_task(task_id, op)

    def _grant(
        self,
        uow: UnitOfWork,
        task: Task,
        actor: Actor,
        owner: str,
        now: datetime,
        ttl: float,
        *,
        forced: bool,
        takeover_reason: str | None = None,
    ) -> Task:
        live = task.lease_live(now)
        generation = task.generation + 1
        expires = now + timedelta(seconds=ttl)
        sha = brief_sha256(task.title, task.body)
        finished = task.status in TERMINAL_STATUSES
        displaced: dict[str, Any] = {}
        if finished and task.completion_event_id is not None:
            # A forced grant on finished work ends that completion; say which one, and its
            # verdict, so the log shows what the override displaced.
            displaced["displaced_completion"] = {
                "event_id": task.completion_event_id,
                "revision": task.completed_revision,
                "review_state": task.review_state.value if task.review_state else None,
                "review_method": task.review_method.value if task.review_method else None,
            }
        if takeover_reason is None:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.CLAIMED,
                {
                    "generation": generation,
                    "ttl_seconds": ttl,
                    "expires_at": to_iso(expires),
                    "from_status": task.status.value,
                    "forced": forced,
                    "revision": task.revision,
                    "sha256": sha,
                    **displaced,
                },
            )
            cause = "claim"
        else:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.FORCE_TAKEOVER,
                {
                    "evicted": task.lease_owner if live else None,
                    "evicted_generation": task.generation if live else None,
                    "new_owner": owner,
                    "generation": generation,
                    "ttl_seconds": ttl,
                    "expires_at": to_iso(expires),
                    "reason": takeover_reason,
                    "from_status": task.status.value,
                    "revision": task.revision,
                    "sha256": sha,
                    **displaced,
                },
            )
            cause = "force_takeover"
        if task.status is not TaskStatus.RUNNING:
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.STATUS,
                {
                    "from": task.status.value,
                    "to": TaskStatus.RUNNING.value,
                    "cause": cause,
                    "generation": generation,
                },
            )
        task = replace(
            task,
            status=TaskStatus.RUNNING,
            generation=generation,
            lease_owner=owner,
            lease_expires_at=expires,
            generation_holder=owner,
            progress=None if finished else task.progress,
            claimed_revision=task.revision,
            claimed_sha256=sha,
            review_state=None if finished else task.review_state,
            review_method=None if finished else task.review_method,
            completion_event_id=None if finished else task.completion_event_id,
            completed_revision=None if finished else task.completed_revision,
            completed_sha256=None if finished else task.completed_sha256,
            completion_attribution=None if finished else task.completion_attribution,
            evidence_state=None if finished else task.evidence_state,
            updated_at=now,
        )
        uow.update_task(task)
        return task

    def acknowledge(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        revision: int,
        *,
        idempotency_key: str | None = None,
    ) -> Task:
        """See :meth:`acknowledge_idempotent`."""
        return self.acknowledge_idempotent(
            actor, task_id, generation, revision, idempotency_key=idempotency_key
        ).task

    def acknowledge_idempotent(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        revision: int,
        *,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """The holder confirms it has read brief ``revision`` (the current one) and works on it.

        Acknowledging a new revision ends the grant bound to the old one and issues the holder a
        new generation (same lease deadline). Every request prepared before the acknowledgement
        carries the old generation and is fenced, so nothing written for the old brief can land
        on the new one. Acknowledging the revision the grant is already bound to changes nothing.
        A retry with the same ``idempotency_key`` (whose first response was lost) returns the
        new generation instead of being fenced.
        """

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            why = self._fence_reason(task, actor, generation, now, mode="lease")
            if why is not None:
                return self._fence_reject(
                    uow, task, actor, now, op="acknowledge", reason=why, presented=generation
                )
            if revision != task.revision:
                return self._revision_reject(
                    uow,
                    task,
                    actor,
                    now,
                    op="acknowledge",
                    generation=generation,
                    presented_revision=revision,
                )
            if task.claimed_revision == revision:
                return task  # already bound to it: nothing changes, nothing to record
            sha = brief_sha256(task.title, task.body)
            new_generation = task.generation + 1
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.ACKNOWLEDGED,
                {
                    "generation": new_generation,
                    "previous_generation": task.generation,
                    "revision": revision,
                    "sha256": sha,
                    "previous_revision": task.claimed_revision,
                    "expires_at": to_iso(task.lease_expires_at) if task.lease_expires_at else None,
                    # the progress reported against the old brief carries over (ADR-022)
                    "progress_retained": task.progress,
                },
            )
            task = replace(
                task,
                generation=new_generation,
                claimed_revision=revision,
                claimed_sha256=sha,
                updated_at=now,
            )
            uow.update_task(task)
            return task

        payload = {"generation": generation, "revision": revision}
        return self._keyed(task_id, actor, idempotency_key, "acknowledge", payload, op)

    def renew(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        *,
        ttl_seconds: float | None = None,
    ) -> Task:
        """Extend a live lease to at least ``now + ttl``. A renewal never shortens a lease."""
        ttl = self._ttl(ttl_seconds)

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            reason = self._fence_reason(task, actor, generation, now, mode="lease")
            if reason is not None:
                return self._fence_reject(
                    uow, task, actor, now, op="renew", reason=reason, presented=generation
                )
            requested = now + timedelta(seconds=ttl)
            current = task.lease_expires_at
            expires = requested if current is None or requested > current else current
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.RENEWED,
                {
                    "generation": task.generation,
                    "ttl_seconds": ttl,
                    "expires_at": to_iso(expires),
                    "extended": expires == requested,
                },
            )
            task = replace(task, lease_expires_at=expires, updated_at=now)
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    def release(
        self, actor: Actor, task_id: int, generation: int | None, *, reason: str | None = None
    ) -> Task:
        """Give the lease back. A running task returns to the queue; a blocked one stays blocked."""
        message = self._message(reason, "reason")

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            why = self._fence_reason(task, actor, generation, now, mode="lease")
            if why is not None:
                return self._fence_reject(
                    uow, task, actor, now, op="release", reason=why, presented=generation
                )
            status = task.status
            if status is TaskStatus.RUNNING:
                status = TaskStatus.QUEUED
                uow.append_event(
                    task.id,
                    now,
                    actor.name,
                    EventType.STATUS,
                    {
                        "from": task.status.value,
                        "to": status.value,
                        "cause": "release",
                        "generation": task.generation,
                    },
                )
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.RELEASED,
                {"generation": task.generation, "reason": "released", "message": message},
            )
            task = replace(
                task, status=status, lease_owner=None, lease_expires_at=None, updated_at=now
            )
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    def force_takeover(
        self,
        actor: Actor,
        task_id: int,
        *,
        reason: str,
        new_owner: str | None = None,
        ttl_seconds: float | None = None,
        expected_completion: int | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        """Manager-only: evict the current holder (if any) and hand out a new generation."""
        return self.force_takeover_idempotent(
            actor,
            task_id,
            reason=reason,
            new_owner=new_owner,
            ttl_seconds=ttl_seconds,
            expected_completion=expected_completion,
            idempotency_key=idempotency_key,
        ).task

    def force_takeover_idempotent(
        self,
        actor: Actor,
        task_id: int,
        *,
        reason: str,
        new_owner: str | None = None,
        ttl_seconds: float | None = None,
        expected_completion: int | None = None,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """See :meth:`force_takeover`. Taking over a task whose completion was accepted must
        name that completion (``expected_completion``); the event records what was displaced.
        """
        self._require_manager(actor, "force takeovers")
        ttl = self._ttl(ttl_seconds)
        why = (self._message(reason, "reason") or "").strip()
        if not why:
            raise ValidationFailed("a force takeover needs a reason", field="reason")
        owner = actor.name if new_owner is None else new_owner
        try:
            validate_agent_name(owner)
        except ValueError as exc:
            raise ValidationFailed(str(exc), field="agent") from exc

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task:
            self._check_displacement(task, expected_completion)
            task = self._observe_expiry(uow, task, now, actor.name)
            return self._grant(uow, task, actor, owner, now, ttl, forced=True, takeover_reason=why)

        payload: dict[str, Any] = {"reason": why, "new_owner": owner, "ttl_seconds": ttl}
        if expected_completion is not None:
            payload["expected_completion"] = expected_completion
        return self._keyed(task_id, actor, idempotency_key, "force", payload, op)

    def reap_expired(self, limit: int = 100, *, budget: int = 1000) -> list[int]:
        """Find expired leases and apply the expiry policy. Returns the task ids handled.

        The scan walks expired leases in ``(deadline, id)`` order, ``limit`` per page. Its
        cursor survives the pass: the next pass continues after the last task this one looked
        at and wraps around to the start once it reaches the end, so a budget filled by tasks
        that keep failing cannot starve the ones behind them. At most ``budget`` tasks are
        attempted per pass. A task that keeps failing is logged, counted and retried with an
        exponential backoff (every 2nd, 4th, ... pass, at most every 64th); :meth:`reaper_stats`
        lists tasks failing now and forgets one as soon as its lease no longer needs the reaper.
        """
        handled: list[int] = []
        attempted = 0
        now = self.clock.now()
        with self._reaper_lock:
            cursor = self._reaper_cursor
            this_pass = self._reaper_passes + 1
        self._reconcile_failing(now)
        start: tuple[str, int] | None = None
        from_start = cursor is None
        wrapped = False  # this pass reached the end and continued from the start
        while attempted < budget:
            page = self.repo.expired_leases(
                now, limit=max(1, min(limit, budget - attempted)), after=cursor
            )
            if not page:
                if from_start or wrapped:
                    break
                wrapped, cursor = True, None  # the end: continue from the start once
                continue
            stop = False
            for deadline, task_id in page:
                if wrapped and start is not None and (deadline, task_id) >= start:
                    stop = True  # back where this pass began
                    break
                if start is None:
                    start = (deadline, task_id)
                cursor = (deadline, task_id)
                with self._reaper_lock:
                    backing_off = self._reaper_retry_at.get(task_id, 0) > this_pass
                if backing_off:
                    continue
                attempted += 1
                expired = False

                def op(uow: UnitOfWork, task: Task, now: datetime) -> Task:
                    nonlocal expired
                    expired = task.lease_expired(now)
                    return self._observe_expiry(uow, task, now, "reaper")

                try:
                    self._write_task(task_id, op)
                except Exception:
                    failures = self._reaper_failed(task_id)
                    log.exception(
                        "reaper failed on a task",
                        extra={"task_id": task_id, "consecutive_failures": failures},
                    )
                    continue
                self._reaper_succeeded(task_id)
                if expired:
                    handled.append(task_id)
                if attempted >= budget:
                    break
            if stop:
                break
        with self._reaper_lock:
            self._reaper_passes += 1
            self._reaper_cursor = cursor
        return handled

    def _reaper_failed(self, task_id: int) -> int:
        with self._reaper_lock:
            self._reaper_failures_total += 1
            failures = self._reaper_failing.get(task_id, 0) + 1
            self._reaper_failing[task_id] = failures
            # retry next pass after the first failure, then after 2, 4, ... passes (at most 64)
            self._reaper_retry_at[task_id] = self._reaper_passes + 1 + min(2 ** (failures - 1), 64)
            return failures

    def _reaper_succeeded(self, task_id: int) -> None:
        with self._reaper_lock:
            self._reaper_failing.pop(task_id, None)
            self._reaper_retry_at.pop(task_id, None)

    def _reconcile_failing(self, now: datetime) -> None:
        """Forget failing tasks whose lease no longer needs the reaper (resolved by any path:
        a claim that observed the expiry, a takeover, a reopen)."""
        with self._reaper_lock:
            failing = list(self._reaper_failing)
        for task_id in failing:
            task = self.repo.get_task(task_id)
            if task is None or not task.lease_expired(now):
                self._reaper_succeeded(task_id)

    def reaper_stats(self) -> dict[str, Any]:
        """Reaper health: passes, failures, and tasks failing now (consecutive failures)."""
        self._reconcile_failing(self.clock.now())
        with self._reaper_lock:
            return {
                "passes": self._reaper_passes,
                "failures_total": self._reaper_failures_total,
                "failing_tasks": {str(k): v for k, v in sorted(self._reaper_failing.items())},
            }

    # ------------------------------------------------------------------------------------
    # worker reports (all fenced)

    def report_progress(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        *,
        percent: int | None = None,
        message: str | None = None,
    ) -> Task:
        text = self._message(message)
        if percent is not None and not 0 <= percent <= 100:
            raise ValidationFailed("percent must be between 0 and 100", field="percent")

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            why = self._fence_reason(task, actor, generation, now, mode="lease")
            if why is not None:
                return self._fence_reject(
                    uow, task, actor, now, op="progress", reason=why, presented=generation
                )
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.PROGRESS,
                {"generation": generation, "percent": percent, "message": text},
            )
            task = replace(
                task, progress=task.progress if percent is None else percent, updated_at=now
            )
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    def report_status(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        status: TaskStatus | str,
        *,
        message: str | None = None,
        revision: int | None = None,
    ) -> Task:
        """Move a leased task to running/blocked/done/failed. Requires a live lease.

        ``done`` must name the brief ``revision`` the worker worked on; it is accepted only if
        that is the current revision and the grant is bound to it (otherwise ``stale_revision``).
        ``failed`` must name the revision its grant is bound to (the one the worker tried, which
        becomes the completion's revision); another one is ``stale_revision`` too. ``blocked`` and
        ``running`` may name one; the event records the presented revision next to the current one.
        """
        target = TaskStatus(status)
        if target not in WORKER_STATUS_TARGETS:
            raise ValidationFailed(
                "workers may report running, blocked, done or failed; use release to requeue",
                field="status",
            )
        if target in TERMINAL_STATUSES and revision is None:
            raise ValidationFailed(
                f"{target.value} must name the brief revision you worked on", field="revision"
            )
        if revision is not None and not 1 <= revision <= INT64_MAX:
            raise ValidationFailed("revision must be a positive integer", field="revision")
        text = self._message(message)

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            why = self._fence_reason(task, actor, generation, now, mode="lease")
            if why is not None:
                return self._fence_reject(
                    uow,
                    task,
                    actor,
                    now,
                    op=f"status:{target.value}",
                    reason=why,
                    presented=generation,
                )
            allowed = _ALLOWED_REPORT_TRANSITIONS.get(task.status, frozenset())
            if target not in allowed:
                raise InvalidTransition(
                    f"cannot move task {task.id} from {task.status.value} to {target.value}",
                    task_id=task.id,
                    task_status=task.status.value,
                    target=target.value,
                )
            if revision is not None and revision > task.revision:
                raise ValidationFailed(
                    f"task {task.id} has no brief revision {revision}", field="revision"
                )
            stale_done = target is TaskStatus.DONE and (
                task.claimed_revision != task.revision or revision != task.revision
            )
            # a failure is reported against the grant's own revision (it may be an older one)
            stale_failure = target is TaskStatus.FAILED and revision != task.claimed_revision
            if self._fencing_enabled and (stale_done or stale_failure):
                return self._revision_reject(
                    uow,
                    task,
                    actor,
                    now,
                    op=f"status:{target.value}",
                    generation=generation,
                    presented_revision=revision,
                )
            data: dict[str, Any] = {
                "from": task.status.value,
                "to": target.value,
                "cause": "report",
                "generation": task.generation,
                "revision": task.revision,
                "presented_revision": revision,
                "claimed_revision": task.claimed_revision,
            }
            if target is TaskStatus.DONE:
                data["sha256"] = brief_sha256(task.title, task.body)
            if text is not None:
                data["message"] = text
            reported = uow.append_event(task.id, now, actor.name, EventType.STATUS, data)
            progress = 100 if target is TaskStatus.DONE else task.progress
            if target in TERMINAL_STATUSES:
                uow.append_event(
                    task.id,
                    now,
                    actor.name,
                    EventType.RELEASED,
                    {"generation": task.generation, "reason": target.value},
                )
                done = target is TaskStatus.DONE
                # The completion is the terminal report of this grant: done (against the
                # current revision) or failed (against the revision the grant is bound to).
                task = replace(
                    task,
                    status=target,
                    lease_owner=None,
                    lease_expires_at=None,
                    progress=progress,
                    review_state=None,
                    review_method=None,
                    completion_event_id=reported.id,
                    completed_revision=task.revision if done else task.claimed_revision,
                    completed_sha256=data["sha256"] if done else task.claimed_sha256,
                    completion_attribution=RECORDED,
                    evidence_state=None,
                    updated_at=now,
                )
            else:
                task = replace(task, status=target, updated_at=now)
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    def add_note(self, actor: Actor, task_id: int, generation: int | None, text: str) -> Task:
        """Attach a free-text note. Managers may comment without a generation."""
        note = self._message(text, "text")
        if not note or not note.strip():
            raise ValidationFailed("a note needs text", field="text")
        unfenced = actor.is_manager and generation is None

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            if not unfenced:
                why = self._fence_reason(task, actor, generation, now, mode="comment")
                if why is not None:
                    return self._fence_reject(
                        uow, task, actor, now, op="note", reason=why, presented=generation
                    )
            uow.append_event(
                task.id, now, actor.name, EventType.NOTE, {"generation": generation, "text": note}
            )
            task = replace(task, updated_at=now)
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    def add_artifact(
        self,
        actor: Actor,
        task_id: int,
        generation: int | None,
        *,
        name: str,
        uri: str,
        sha256: str | None = None,
    ) -> Task:
        name = name.strip()
        if not name or len(name) > MAX_TITLE:
            raise ValidationFailed("artifact name must be 1-200 characters", field="name")
        if not uri or len(uri) > 2000:
            raise ValidationFailed("artifact uri must be 1-2000 characters", field="uri")
        if sha256 is not None and not SHA256_RE.fullmatch(sha256):
            raise ValidationFailed("sha256 must be 64 lowercase hex characters", field="sha256")

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task | DomainError:
            task = self._observe_expiry(uow, task, now, actor.name)
            why = self._fence_reason(task, actor, generation, now, mode="holder")
            if why is not None:
                return self._fence_reject(
                    uow, task, actor, now, op="artifact", reason=why, presented=generation
                )
            # The artifact is bound to the brief revision of the grant it was written under;
            # one recorded after the completion stays in the log but is not its evidence.
            uow.append_event(
                task.id,
                now,
                actor.name,
                EventType.ARTIFACT,
                {
                    "generation": generation,
                    "name": name,
                    "uri": uri,
                    "sha256": sha256,
                    "revision": task.claimed_revision,
                },
            )
            task = replace(task, updated_at=now)
            uow.update_task(task)
            return task

        return self._write_task(task_id, op)

    # ------------------------------------------------------------------------------------
    # verified completion

    def review(
        self,
        actor: Actor,
        task_id: int,
        verdict: ReviewVerdict | str,
        *,
        reason: str,
        expected_completion: int | None,
        reopen: bool = True,
        trusted_check: acceptance_mod.TrustedCheck | None = None,
        idempotency_key: str | None = None,
    ) -> Task:
        """See :meth:`review_idempotent`."""
        return self.review_idempotent(
            actor,
            task_id,
            verdict,
            reason=reason,
            expected_completion=expected_completion,
            reopen=reopen,
            trusted_check=trusted_check,
            idempotency_key=idempotency_key,
        ).task

    def review_idempotent(
        self,
        actor: Actor,
        task_id: int,
        verdict: ReviewVerdict | str,
        *,
        reason: str,
        expected_completion: int | None,
        reopen: bool = True,
        trusted_check: acceptance_mod.TrustedCheck | None = None,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """Manager-only: accept or reject the completion a done task rests on.

        ``expected_completion`` is the completion event id the verdict is about (from the task's
        ``completion_event_id``); if the task rests on another one, 409 ``completion-conflict``.

        Without ``trusted_check`` this records a manager's verdict. With it, it records the
        result of a check the manager side ran outside the worker's copy against a pinned
        result: ``artifact_sha256`` must be the digest of an artifact bound to the completion,
        and the verdict must follow the check's exit code. A rejection reopens the task by
        default (the finishing generation is revoked).

        A task that requires ``trusted:<name>`` accepts only the result of check ``<name>``
        (another name is 409 ``check-mismatch``). A manager acceptance of such a task without
        that result is recorded as ``manager_override``: its own category, never verified.
        """
        self._require_manager(actor, "review tasks")
        decision = ReviewVerdict(verdict)
        why = (self._message(reason, "reason") or "").strip()
        if not why:
            raise ValidationFailed("a review needs a reason", field="reason")
        if trusted_check is not None:
            self._validate_trusted_check(trusted_check, decision)

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task:
            self._require_completion(task, expected_completion)
            extra: dict[str, Any] = {}
            method = acceptance_mod.ReviewMethod.REVIEW
            checker: str | None = None
            required = acceptance_mod.trusted_check_name(task.acceptance)
            if trusted_check is not None and required not in (None, trusted_check.name):
                raise CheckMismatch(
                    f"task {task.id} requires the trusted check {required!r}; this result is"
                    f" from {trusted_check.name!r}",
                    task_id=task.id,
                    required=required,
                    presented=trusted_check.name,
                )
            if (
                trusted_check is None
                and required is not None
                and decision is ReviewVerdict.ACCEPTED
            ):
                method = acceptance_mod.ReviewMethod.MANAGER_OVERRIDE
                extra["override"] = {"required": task.acceptance}
            if trusted_check is not None:
                evidence = acceptance_mod.completion_evidence(task, uow.events_for(task.id))
                pinned = evidence.pinned(trusted_check.artifact_sha256)
                if pinned is None:
                    raise ValidationFailed(
                        f"no artifact of task {task.id}'s completion (event"
                        f" {task.completion_event_id}) has sha256 {trusted_check.artifact_sha256}",
                        field="artifact_sha256",
                    )
                method = acceptance_mod.ReviewMethod.TRUSTED_CHECK
                checker = trusted_check.name
                extra["check"] = {
                    "name": trusted_check.name,
                    "command": trusted_check.command,
                    "exit_code": trusted_check.exit_code,
                    "output_sha256": trusted_check.output_sha256,
                    "suite_sha256": trusted_check.suite_sha256,
                    "artifact": {
                        "event_id": pinned.id,
                        "name": pinned.data.get("name"),
                        "sha256": trusted_check.artifact_sha256,
                    },
                }
            return self._record_review(
                uow, task, actor, now, decision, why, method, checker, reopen, extra
            )

        payload = {
            "verdict": decision.value,
            "reason": why,
            "expected_completion": expected_completion,
            "reopen": reopen,
            "trusted_check": None if trusted_check is None else asdict(trusted_check),
        }
        return self._keyed(task_id, actor, idempotency_key, "review", payload, op)

    @staticmethod
    def _validate_trusted_check(check: acceptance_mod.TrustedCheck, verdict: ReviewVerdict) -> None:
        if not acceptance_mod.CHECK_NAME_RE.fullmatch(check.name):
            raise ValidationFailed("invalid trusted check name", field="name")
        if not SHA256_RE.fullmatch(check.artifact_sha256):
            raise ValidationFailed(
                "artifact_sha256 must be 64 lowercase hex characters", field="artifact_sha256"
            )
        if check.output_sha256 is not None and not SHA256_RE.fullmatch(check.output_sha256):
            raise ValidationFailed(
                "output_sha256 must be 64 lowercase hex characters", field="output_sha256"
            )
        if check.suite_sha256 is not None and not SHA256_RE.fullmatch(check.suite_sha256):
            raise ValidationFailed(
                "suite_sha256 must be 64 lowercase hex characters", field="suite_sha256"
            )
        if not check.command.strip() or len(check.command) > MAX_MESSAGE:
            raise ValidationFailed("a trusted check names its command", field="command")
        if not -(2**31) <= check.exit_code < 2**31:
            raise ValidationFailed("exit_code is out of range", field="exit_code")
        if (check.exit_code == 0) != (verdict is ReviewVerdict.ACCEPTED):
            raise ValidationFailed(
                "a trusted check accepts exactly when its command exited with 0",
                field="verdict",
            )

    def run_acceptance_check(
        self,
        actor: Actor,
        task_id: int,
        *,
        expected_completion: int | None,
        reopen: bool = True,
        idempotency_key: str | None = None,
    ) -> Task:
        """See :meth:`run_acceptance_check_idempotent`."""
        return self.run_acceptance_check_idempotent(
            actor,
            task_id,
            expected_completion=expected_completion,
            reopen=reopen,
            idempotency_key=idempotency_key,
        ).task

    def run_acceptance_check_idempotent(
        self,
        actor: Actor,
        task_id: int,
        *,
        expected_completion: int | None,
        reopen: bool = True,
        idempotency_key: str | None = None,
    ) -> Outcome:
        """Manager-only: evaluate the task's ``evidence:<id>`` requirement and record it.

        An evidence check only looks at what the worker recorded for the completion. Its result
        is an observation (``evidence_state``), stored apart from the verdict: it does not fill
        the review slot, so a manager review or a trusted check can still follow, and it is not
        verified quality. A failed check reopens the task (unless ``reopen`` is false) only while
        the completion has no verdict yet.
        """
        self._require_manager(actor, "run acceptance checks")

        def op(uow: UnitOfWork, task: Task, now: datetime) -> Task:
            name = acceptance_mod.evidence_check_name(task.acceptance)
            if name is None:
                raise ValidationFailed(
                    f"task {task.id} has no evidence check requirement (trusted checks are"
                    " recorded with a review that carries the check result)",
                    field="acceptance",
                )
            self._require_completion(task, expected_completion, verdict=False)
            evidence = acceptance_mod.completion_evidence(task, uow.events_for(task.id))
            result = acceptance_mod.run_evidence_check(name, evidence)
            decision = ReviewVerdict.ACCEPTED if result.accepted else ReviewVerdict.REJECTED
            return self._record_review(
                uow,
                task,
                actor,
                now,
                decision,
                result.reason,
                acceptance_mod.ReviewMethod.EVIDENCE_CHECK,
                name,
                reopen and task.review_state is None,
                {"evidence": [a.id for a in evidence.artifacts]},
            )

        payload = {"expected_completion": expected_completion, "reopen": reopen}
        return self._keyed(task_id, actor, idempotency_key, "check", payload, op)

    @staticmethod
    def _check_generation(task: Task, expected: int) -> None:
        if expected != task.generation:
            raise GenerationConflict(
                f"task {task.id} is on generation {task.generation}, not {expected};"
                " it changed since you read it",
                task_id=task.id,
                generation=task.generation,
                expected_generation=expected,
            )

    def _check_displacement(self, task: Task, expected: int | None) -> None:
        """A forced grant may displace an accepted completion only if the caller names it."""
        if expected is not None:
            self._check_completion(task, expected, "displace")
        elif task.review_state is ReviewVerdict.ACCEPTED and task.completion_event_id is not None:
            self._check_completion(task, None, "displace")

    @staticmethod
    def _check_completion(task: Task, expected: int | None, what: str) -> None:
        """The caller must name the completion the task rests on (lost-response safety)."""
        if expected is None:
            raise PreconditionRequired(
                f"name the completion you {what} (expected_completion: the task's"
                f" completion_event_id, now {task.completion_event_id})",
                field="expected_completion",
                completion_event_id=task.completion_event_id,
            )
        if expected != task.completion_event_id:
            raise CompletionConflict(
                f"task {task.id} rests on completion {task.completion_event_id}, not {expected};"
                " it changed since you read it",
                task_id=task.id,
                completion_event_id=task.completion_event_id,
                expected_completion=expected,
            )

    @classmethod
    def _require_completion(cls, task: Task, expected: int | None, *, verdict: bool = True) -> None:
        if task.status is not TaskStatus.DONE or task.completion_event_id is None:
            raise InvalidTransition(
                f"task {task.id} is {task.status.value}; only a done task's completion can be"
                " reviewed",
                task_id=task.id,
                task_status=task.status.value,
            )
        if verdict and task.review_state is not None:
            raise InvalidTransition(
                f"task {task.id} was already reviewed ({task.review_state.value})",
                task_id=task.id,
                task_status=task.status.value,
            )
        cls._check_completion(task, expected, "review")
        if task.completed_revision != task.revision:  # pragma: no cover - revise forbids it
            raise InvalidTransition(
                f"task {task.id}'s completion was reported against revision"
                f" {task.completed_revision}, the brief is at {task.revision}",
                task_id=task.id,
                task_status=task.status.value,
            )

    def _record_review(
        self,
        uow: UnitOfWork,
        task: Task,
        actor: Actor,
        now: datetime,
        verdict: ReviewVerdict,
        reason: str,
        method: acceptance_mod.ReviewMethod,
        checker: str | None,
        reopen: bool,
        extra: dict[str, Any],
    ) -> Task:
        uow.append_event(
            task.id,
            now,
            actor.name,
            EventType.REVIEWED,
            {
                "verdict": verdict.value,
                "reason": reason,
                "method": method.value,
                "checker": checker,
                "completion_event_id": task.completion_event_id,
                "revision": task.completed_revision,
                "sha256": task.completed_sha256,
                "generation": task.generation,
                "done_by": task.generation_holder,
                "attribution": task.completion_attribution,
                **extra,
            },
        )
        if method is acceptance_mod.ReviewMethod.EVIDENCE_CHECK:
            task = replace(task, evidence_state=verdict, updated_at=now)
            cause = "evidence_rejected"
        else:
            task = replace(task, review_state=verdict, review_method=method, updated_at=now)
            cause = "review_rejected"
        if verdict is ReviewVerdict.REJECTED and reopen:
            task = self._reopen(uow, task, actor, now, cause=cause)
        uow.update_task(task)
        return task

    # ------------------------------------------------------------------------------------
    # reads

    def get_task(self, task_id: int) -> Task:
        task = self.repo.get_task(task_id)
        if task is None:
            raise NotFound(f"task {task_id} does not exist", task_id=task_id)
        return task

    def list_tasks(self, flt: TaskFilter | None = None) -> tuple[list[Task], int]:
        return self.repo.list_tasks(flt or TaskFilter())

    def get_revisions(self, task_id: int) -> list[Revision]:
        with self.repo.snapshot() as view:
            if view.get_task(task_id) is None:
                raise NotFound(f"task {task_id} does not exist", task_id=task_id)
            return view.get_revisions(task_id)

    def get_events(self, task_id: int) -> list[Event]:
        with self.repo.snapshot() as view:
            if view.get_task(task_id) is None:
                raise NotFound(f"task {task_id} does not exist", task_id=task_id)
            return view.get_events(task_id=task_id)

    def get_task_detail(
        self,
        task_id: int,
        *,
        events_limit: int = 100,
        events_before: int | None = None,
        revisions_limit: int = 50,
    ) -> TaskDetail:
        """A task plus its newest events and revisions (bounded), from one read snapshot."""
        events_limit = max(1, min(events_limit, MAX_PAGE))
        revisions_limit = max(1, min(revisions_limit, MAX_PAGE))
        with self.repo.snapshot() as view:
            task = view.get_task(task_id)
            if task is None:
                raise NotFound(f"task {task_id} does not exist", task_id=task_id)
            return TaskDetail(
                task=task,
                revisions=view.get_revisions(task_id, limit=revisions_limit, newest=True),
                revisions_total=view.count_revisions(task_id),
                events=view.get_events(
                    task_id=task_id, before_id=events_before, limit=events_limit, newest=True
                ),
                events_total=view.count_events(task_id),
                cursor=view.max_event_id(),
            )

    def get_events_page(
        self, task_id: int, *, after_id: int = 0, limit: int = 100
    ) -> tuple[list[Event], int]:
        """Events of one task after ``after_id`` (oldest first) and the task's event total."""
        limit = max(1, min(limit, MAX_PAGE))
        with self.repo.snapshot() as view:
            if view.get_task(task_id) is None:
                raise NotFound(f"task {task_id} does not exist", task_id=task_id)
            return (
                view.get_events(task_id=task_id, after_id=after_id, limit=limit),
                view.count_events(task_id),
            )

    def get_revisions_page(
        self, task_id: int, *, after: int = 0, limit: int = 100
    ) -> tuple[list[Revision], int]:
        limit = max(1, min(limit, MAX_PAGE))
        with self.repo.snapshot() as view:
            if view.get_task(task_id) is None:
                raise NotFound(f"task {task_id} does not exist", task_id=task_id)
            return (
                view.get_revisions(task_id, after=after, limit=limit),
                view.count_revisions(task_id),
            )

    def board_snapshot(self, filters: Sequence[TaskFilter]) -> BoardSnapshot:
        """Several task lists, the status counts and the event cursor from one snapshot."""
        with self.repo.snapshot() as view:
            columns = []
            for flt in filters:
                tasks, total = view.list_tasks(flt)
                status = flt.statuses[0] if len(flt.statuses) == 1 else TaskStatus.QUEUED
                columns.append(BoardColumn(status, tasks, total))
            return BoardSnapshot(view.counts_by_status(), columns, view.max_event_id())
