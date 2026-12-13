"""Typed response shapes of the board API, as returned by the client SDK.

They mirror the server's pydantic models in :mod:`dispatchboard.api.schemas` (a test checks that
the keys match), so mypy can check the SDK, the CLI and the MCP server against the wire format.
Timestamps are ISO 8601 strings on the wire.
"""

from __future__ import annotations

from typing import Any, NotRequired, TypedDict


class LeaseDict(TypedDict):
    owner: str
    expires_at: str
    live: bool
    seconds_left: float


class TaskDict(TypedDict):
    id: int
    status: str
    title: str
    body: str
    revision: int
    priority: int
    labels: list[str]
    created_by: str
    created_at: str
    updated_at: str
    generation: int
    generation_holder: str | None
    claimed_revision: int | None
    claimed_sha256: str | None
    needs_ack: bool
    lease: LeaseDict | None
    progress: int | None
    acceptance: str | None
    review_state: str | None
    review_method: str | None
    evidence_state: str | None
    verified: bool
    acceptance_state: str
    completion_event_id: int | None
    completed_revision: int | None
    completed_sha256: str | None
    completion_attribution: str | None
    replay: ReplayDict | None


class ReplayDict(TypedDict):
    """On an idempotent replay: when the original outcome was recorded, and the task now.

    If ``original_outcome_available`` is false the response has no task fields at all, only
    ``replay`` (a key recorded before outcomes were stored)."""

    recorded_at: str
    original_outcome_available: bool
    current: TaskDict


class RevisionDict(TypedDict):
    revision: int
    title: str
    body: str
    sha256: str
    created_by: str
    created_at: str


class EventDict(TypedDict):
    id: int
    task_id: int
    ts: str
    actor: str
    type: str
    data: dict[str, Any]


class TaskDetailDict(TaskDict):
    revisions: list[RevisionDict]
    revisions_total: int
    events: list[EventDict]
    events_total: int
    cursor: int
    server_time: str


class TaskPageDict(TypedDict):
    items: list[TaskDict]
    total: int
    limit: int
    offset: int
    server_time: str


class EventPageDict(TypedDict):
    items: list[EventDict]
    total: int
    next_after: int | None


class RevisionPageDict(TypedDict):
    items: list[RevisionDict]
    total: int
    next_after: int | None


class SummaryDict(TypedDict):
    counts: dict[str, int]
    last_event_id: int
    server_time: str
    expiry_policy: str


class BoardColumnDict(TypedDict):
    status: str
    items: list[TaskDict]
    total: int


class BoardDict(TypedDict):
    counts: dict[str, int]
    columns: list[BoardColumnDict]
    cursor: int
    server_time: str
    expiry_policy: str


class WhoAmIDict(TypedDict):
    agent: str
    role: str


class TrustedCheckDict(TypedDict):
    """Request body: the result of a manager-side check against a pinned worker result."""

    name: str
    artifact_sha256: str
    command: str
    exit_code: int
    output_sha256: str | None
    suite_sha256: NotRequired[str | None]


class ConfigDict(TypedDict):
    public_read: bool
    demo: bool
    expiry_policy: str
    min_ttl: float
    default_ttl: float
    max_ttl: float
