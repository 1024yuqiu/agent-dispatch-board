"""Request and response models for the REST API.

The public SDK (:mod:`dispatchboard.types`) mirrors the response models as ``TypedDict``s; a
test keeps the two in sync.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..models import Event, Revision, Task, TaskStatus

INT64_MAX = 2**63 - 1
MAX_TTL_INPUT = 1e9

Generation = Annotated[int | None, Field(ge=0, le=INT64_MAX)]
TtlSeconds = Annotated[float | None, Field(gt=0, le=MAX_TTL_INPUT, allow_inf_nan=False)]


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class LeaseOut(_Out):
    owner: str
    expires_at: datetime
    live: bool
    seconds_left: float = Field(description="Seconds until expiry at server time (0 if expired)")


def acceptance_state(task: Task) -> str:
    if task.review_state is not None:
        return task.review_state.value
    if task.status is TaskStatus.DONE:
        return "pending" if task.acceptance else "unreviewed"
    return "not_done"


class TaskOut(_Out):
    id: int
    status: TaskStatus
    title: str
    body: str
    revision: int
    priority: int
    labels: list[str]
    created_by: str
    created_at: datetime
    updated_at: datetime
    generation: int = Field(description="Fencing token. Bumped by every claim or force takeover")
    generation_holder: str | None
    claimed_revision: int | None = Field(
        description="Brief revision the newest grant is bound to (claim, takeover or ack)"
    )
    claimed_sha256: str | None
    needs_ack: bool = Field(
        description="The brief changed after the grant: the holder must acknowledge it"
    )
    lease: LeaseOut | None
    progress: int | None
    acceptance: str | None = Field(
        description="'review', 'trusted:<name>', 'evidence:<id>' or null"
    )
    review_state: str | None = Field(description="Verdict on the current completion, if any")
    review_method: str | None = Field(
        description="review, trusted_check or manager_override (an acceptance without the"
        " required trusted check; not verification)"
    )
    evidence_state: str | None = Field(
        default=None,
        description="Latest evidence-presence observation on the completion (not a verdict)",
    )
    verified: bool = Field(
        description="Accepted by a manager review or a trusted check, on a recorded (not legacy)"
        " completion"
    )
    acceptance_state: str = Field(
        description="not_done, unreviewed, pending (needs a review), accepted or rejected"
    )
    completion_event_id: int | None = Field(
        description="The status event that reported the current done (every verdict names it)"
    )
    completed_revision: int | None
    completed_sha256: str | None
    completion_attribution: str | None = Field(
        default=None,
        description="recorded, or legacy: reported before completions were recorded with their"
        " binding (unverifiable; never counts as verified)",
    )
    replay: ReplayOut | None = Field(
        default=None,
        description="Only on an idempotent replay: the body above is the original outcome;"
        " this holds when it was recorded and the task as it is now",
    )

    @classmethod
    def build(cls, task: Task, now: datetime, replay: ReplayOut | None = None) -> TaskOut:
        lease = None
        if task.lease_owner is not None and task.lease_expires_at is not None:
            left = (task.lease_expires_at - now).total_seconds()
            lease = LeaseOut(
                owner=task.lease_owner,
                expires_at=task.lease_expires_at,
                live=left > 0,
                seconds_left=round(max(0.0, left), 3),
            )
        return cls(
            id=task.id,
            status=task.status,
            title=task.title,
            body=task.body,
            revision=task.revision,
            priority=task.priority,
            labels=list(task.labels),
            created_by=task.created_by,
            created_at=task.created_at,
            updated_at=task.updated_at,
            generation=task.generation,
            generation_holder=task.generation_holder,
            claimed_revision=task.claimed_revision,
            claimed_sha256=task.claimed_sha256,
            needs_ack=task.needs_ack and lease is not None and lease.live,
            lease=lease,
            progress=task.progress,
            acceptance=task.acceptance,
            review_state=task.review_state.value if task.review_state else None,
            review_method=task.review_method.value if task.review_method else None,
            evidence_state=task.evidence_state.value if task.evidence_state else None,
            verified=task.verified,
            acceptance_state=acceptance_state(task),
            completion_event_id=task.completion_event_id,
            completed_revision=task.completed_revision,
            completed_sha256=task.completed_sha256,
            completion_attribution=task.completion_attribution,
            replay=replay,
        )


class ReplayOut(_Out):
    recorded_at: datetime = Field(
        description="When the original request was applied. The body's lease fields (live,"
        " seconds_left) are as of this moment; only `current` says what holds now"
    )
    original_outcome_available: bool = Field(
        default=True, description="The body is the outcome the original request recorded"
    )
    current: TaskOut = Field(description="The task as it is now (it may have moved on)")


class LegacyReplayDetail(_Out):
    recorded_at: datetime
    original_outcome_available: Literal[False] = False
    current: TaskOut = Field(description="The task as it is now; not the original outcome")


class LegacyReplayOut(_Out):
    """A replay of a key recorded before outcomes were stored: there is no original outcome to
    return, so the body has none (no task fields), only ``replay``."""

    replay: LegacyReplayDetail


TaskOut.model_rebuild()


class RevisionOut(_Out):
    revision: int
    title: str
    body: str
    sha256: str
    created_by: str
    created_at: datetime

    @classmethod
    def build(cls, rev: Revision) -> RevisionOut:
        return cls(
            revision=rev.revision,
            title=rev.title,
            body=rev.body,
            sha256=rev.sha256,
            created_by=rev.created_by,
            created_at=rev.created_at,
        )


class EventOut(_Out):
    id: int
    task_id: int
    ts: datetime
    actor: str
    type: str
    data: dict[str, Any]

    @classmethod
    def build(cls, ev: Event) -> EventOut:
        return cls(
            id=ev.id,
            task_id=ev.task_id,
            ts=ev.ts,
            actor=ev.actor,
            type=ev.type.value,
            data=ev.data,
        )


class TaskDetailOut(TaskOut):
    revisions: list[RevisionOut] = Field(description="The newest revisions (bounded), oldest first")
    revisions_total: int
    events: list[EventOut] = Field(description="The newest events (bounded), oldest first")
    events_total: int
    cursor: int = Field(description="Newest event id in the log when this view was read")
    server_time: datetime


class EventPageOut(BaseModel):
    items: list[EventOut]
    total: int
    next_after: int | None = Field(description="Pass as ?after= for the next page, if any")


class RevisionPageOut(BaseModel):
    items: list[RevisionOut]
    total: int
    next_after: int | None


class TaskListOut(BaseModel):
    items: list[TaskOut]
    total: int
    limit: int
    offset: int
    server_time: datetime


class SummaryOut(BaseModel):
    counts: dict[str, int]
    last_event_id: int
    server_time: datetime
    expiry_policy: str


class BoardColumnOut(BaseModel):
    status: str
    items: list[TaskOut]
    total: int


class BoardOut(BaseModel):
    counts: dict[str, int]
    columns: list[BoardColumnOut]
    cursor: int = Field(description="Subscribe to /events/stream?after=<cursor> to stay current")
    server_time: datetime
    expiry_policy: str


class WhoAmIOut(BaseModel):
    agent: str
    role: str


class ConfigOut(BaseModel):
    public_read: bool
    demo: bool
    expiry_policy: str
    min_ttl: float
    default_ttl: float
    max_ttl: float


# -- requests ----------------------------------------------------------------------------


class CreateTaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=50_000)
    priority: int = Field(default=0, ge=-1000, le=1000)
    labels: list[str] = Field(default_factory=list, max_length=12)
    acceptance: str | None = Field(
        default=None,
        max_length=100,
        description="'review', 'trusted:<check name>' or 'evidence:<id>'",
    )


class ReviseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=50_000)
    reopen: bool = Field(default=False, description="Requeue a done, failed or blocked task")
    expected_revision: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="The revision this edit is based on (or send If-Match). Required.",
    )
    expected_completion: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="Reopening a done/failed task: its completion_event_id (required then)",
    )
    expected_generation: int | None = Field(
        default=None,
        ge=0,
        le=INT64_MAX,
        description="Reopening unfinished work (blocked, or queued with a holder): the task's"
        " generation (required then)",
    )


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ttl_seconds: TtlSeconds = None
    force: bool = Field(default=False, description="Managers only: claim a done/failed task")
    expected_completion: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="With force on an accepted task: the completion_event_id it displaces",
    )


class RenewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: Generation = None
    ttl_seconds: TtlSeconds = None


class AckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: Generation = None
    revision: int = Field(ge=1, le=INT64_MAX, description="The brief revision you have read")


class ProgressReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["progress"]
    generation: Generation = None
    percent: int | None = Field(default=None, ge=0, le=100)
    message: str | None = Field(default=None, max_length=4000)


class StatusReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["status"]
    generation: Generation = None
    status: Literal["running", "blocked", "done", "failed"]
    message: str | None = Field(default=None, max_length=4000)
    revision: int | None = Field(
        default=None, ge=1, le=INT64_MAX, description="The brief revision you worked on"
    )


class NoteReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["note"]
    generation: Generation = None
    text: str = Field(min_length=1, max_length=4000)


class ArtifactReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["artifact"]
    generation: Generation = None
    name: str = Field(min_length=1, max_length=200)
    uri: str = Field(min_length=1, max_length=2000)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


ReportIn = Annotated[
    ProgressReport | StatusReport | NoteReport | ArtifactReport, Field(discriminator="type")
]


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: Generation = None
    reason: str | None = Field(default=None, max_length=4000)


class ForceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: str | None = Field(default=None, description="New owner; defaults to the caller")
    reason: str = Field(min_length=1, max_length=4000)
    ttl_seconds: TtlSeconds = None
    expected_completion: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="On a task whose completion was accepted: that completion_event_id",
    )


class TrustedCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64, description="The check's name")
    artifact_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="The pinned result: sha256 of an artifact of the completion",
    )
    command: str = Field(min_length=1, max_length=4000, description="What the manager side ran")
    exit_code: int = Field(ge=-(2**31), lt=2**31)
    output_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    suite_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Digest of the exact set of checks that ran (bound into the verdict)",
    )


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["accepted", "rejected"]
    reason: str = Field(min_length=1, max_length=4000)
    reopen: bool = Field(default=True, description="On rejection, requeue the task for rework")
    trusted_check: TrustedCheckIn | None = Field(
        default=None,
        description="Record the result of a manager-side check against a pinned result",
    )
    expected_completion: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="The completion_event_id this is about (required; 428 without it)",
    )


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reopen: bool = Field(default=True, description="On rejection, requeue the task for rework")
    expected_completion: int | None = Field(
        default=None,
        ge=1,
        le=INT64_MAX,
        description="The completion_event_id this is about (required; 428 without it)",
    )
