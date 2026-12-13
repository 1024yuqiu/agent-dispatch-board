"""Domain value objects. Plain frozen dataclasses with no I/O."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, fields
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from .clock import from_iso, to_iso


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


TERMINAL_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.FAILED})


class EventType(StrEnum):
    CREATED = "created"
    REVISED = "revised"
    CLAIMED = "claimed"
    RENEWED = "renewed"
    PROGRESS = "progress"
    STATUS = "status"
    NOTE = "note"
    ARTIFACT = "artifact"
    RELEASED = "released"
    LEASE_EXPIRED = "lease_expired"
    CLAIM_REJECTED = "claim_rejected"
    FENCE_REJECTED = "fence_rejected"
    FORCE_TAKEOVER = "force_takeover"
    ACKNOWLEDGED = "acknowledged"
    REVOKED = "revoked"
    REVIEWED = "reviewed"


class ReviewVerdict(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class ReviewMethod(StrEnum):
    """How a verdict was reached. Only the first two count as verified quality."""

    REVIEW = "review"  # a manager's verdict
    TRUSTED_CHECK = "trusted_check"  # a manager-side check against a pinned result
    EVIDENCE_CHECK = "evidence_check"  # evidence presence only; not verification
    # a manager accepted a task that requires a trusted check without that check's result
    MANAGER_OVERRIDE = "manager_override"


VERIFIED_METHODS = frozenset({ReviewMethod.REVIEW, ReviewMethod.TRUSTED_CHECK})

RECORDED = "recorded"
LEGACY = "legacy"


@dataclass(frozen=True, slots=True)
class EventFormats:
    """Where each historical event format ends in a board's log (``board_meta``).

    Event ids follow commit order, so a format is a prefix range of ids:

    * format 1, ids ``<= first_through``: written by the first release (schema 1). Grants name
      no revision, reports name none, a reopen revokes the holder without a ``revoked`` event.
    * format 2, ids ``<= second_through``: written by the second release (schema 3). Grants and
      reports name the current revision, but a report names no presented revision and ``done``
      no digest; an acknowledgement keeps the generation; a verdict names no completion.
    * format 3, every later id: the current schema.

    Completions up to ``second_through`` predate the completion record: they are ``legacy``.
    """

    first_through: int = 0
    second_through: int = 0

    def of(self, event_id: int) -> int:
        if event_id <= self.first_through:
            return 1
        if event_id <= self.second_through:
            return 2
        return 3


class Role(StrEnum):
    MANAGER = "manager"
    WORKER = "worker"


class ExpiryPolicy(StrEnum):
    """What happens to a running task whose lease expired."""

    REQUEUE = "requeue"
    BLOCK = "block"


SYSTEM_ACTOR = "system"
RESERVED_AGENT_NAMES = frozenset({SYSTEM_ACTOR, "reaper", "anonymous"})
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def validate_agent_name(name: str) -> str:
    if not AGENT_NAME_RE.fullmatch(name):
        raise ValueError(
            "agent names must be 1-64 chars of lowercase letters, digits, '.', '_' or '-'"
        )
    if name in RESERVED_AGENT_NAMES:
        raise ValueError(f"agent name {name!r} is reserved")
    return name


@dataclass(frozen=True, slots=True)
class Actor:
    """An authenticated caller of the domain service."""

    name: str
    role: Role

    @property
    def is_manager(self) -> bool:
        return self.role is Role.MANAGER


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n")


def brief_sha256(title: str, body: str) -> str:
    """sha256 over the normalized brief text: ``title + "\\n" + body`` with CRLF -> LF."""
    normalized = normalize_text(f"{title}\n{body}")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    status: TaskStatus
    title: str
    body: str
    revision: int
    priority: int
    labels: tuple[str, ...]
    created_by: str
    created_at: datetime
    updated_at: datetime
    generation: int
    lease_owner: str | None
    lease_expires_at: datetime | None
    generation_holder: str | None
    progress: int | None
    # The brief revision the current grant is bound to (set by claim / takeover, moved forward
    # only by an explicit acknowledgement) and its sha256.
    claimed_revision: int | None = None
    claimed_sha256: str | None = None
    # Optional acceptance requirement ("review", "trusted:<name>" or "evidence:<id>") and the
    # verdict on the current done state (reset whenever the task is reopened).
    acceptance: str | None = None
    review_state: ReviewVerdict | None = None
    # The completion the current done state rests on: the id of the status event that reported
    # it, and the brief revision and digest it was reported against. Set by a done report,
    # cleared when the task is reopened or granted again. Every verdict names this completion.
    completion_event_id: int | None = None
    completed_revision: int | None = None
    completed_sha256: str | None = None
    review_method: ReviewMethod | None = None
    # "recorded": the completion was reported under the completion-record schema, with its
    # revision binding; "legacy": it predates that schema and its attribution is unverifiable,
    # so no verdict on it counts as verified quality. None without a completion.
    completion_attribution: str | None = None
    # The latest evidence-presence observation on the current completion. It is kept apart
    # from the verdict: it never fills the review slot.
    evidence_state: ReviewVerdict | None = None

    @property
    def verified(self) -> bool:
        """Accepted by a verifying method, on a completion recorded with its binding."""
        return (
            self.review_state is ReviewVerdict.ACCEPTED
            and self.review_method in VERIFIED_METHODS
            and self.completion_attribution != LEGACY
        )

    def lease_live(self, now: datetime) -> bool:
        return (
            self.lease_owner is not None
            and self.lease_expires_at is not None
            and self.lease_expires_at > now
        )

    def lease_expired(self, now: datetime) -> bool:
        """A lease is still recorded but its expiry time has passed."""
        return (
            self.lease_owner is not None
            and self.lease_expires_at is not None
            and self.lease_expires_at <= now
        )

    @property
    def needs_ack(self) -> bool:
        """The brief changed since the holder's grant was issued or last acknowledged."""
        return self.claimed_revision is not None and self.claimed_revision != self.revision


_TASK_TIMES = frozenset({"created_at", "updated_at", "lease_expires_at"})


def task_record(task: Task) -> dict[str, Any]:
    """A JSON-ready copy of every field of ``task`` (stored as an idempotent outcome)."""
    out: dict[str, Any] = {}
    for f in fields(Task):
        value = getattr(task, f.name)
        if f.name in _TASK_TIMES:
            value = to_iso(value) if value is not None else None
        elif isinstance(value, StrEnum):
            value = value.value
        elif isinstance(value, tuple):
            value = list(value)
        out[f.name] = value
    return out


def task_from_record(data: dict[str, Any]) -> Task:
    """The inverse of :func:`task_record`."""
    values = dict(data)
    for name in _TASK_TIMES:
        values[name] = from_iso(values[name]) if values.get(name) else None
    values["status"] = TaskStatus(values["status"])
    values["labels"] = tuple(values.get("labels") or ())
    review, method = values.get("review_state"), values.get("review_method")
    values["review_state"] = ReviewVerdict(review) if review else None
    values["review_method"] = ReviewMethod(method) if method else None
    evidence = values.get("evidence_state")
    values["evidence_state"] = ReviewVerdict(evidence) if evidence else None
    if values.get("completion_event_id") is not None and not values.get("completion_attribution"):
        # stored before completions were attributed: unverifiable, never "recorded"
        values["completion_attribution"] = LEGACY
    known = {f.name for f in fields(Task)}
    return Task(**{k: v for k, v in values.items() if k in known})


@dataclass(frozen=True, slots=True)
class Revision:
    task_id: int
    revision: int
    title: str
    body: str
    sha256: str
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    task_id: int
    ts: datetime
    actor: str
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TaskFilter:
    statuses: tuple[TaskStatus, ...] = ()
    owner: str | None = None
    created_by: str | None = None
    label: str | None = None
    exclude_label: str | None = None
    query: str | None = None
    order: TaskOrder = "updated"
    limit: int = 100
    offset: int = 0
    with_total: bool = True


type TaskOrder = Literal["updated", "queue", "id"]
