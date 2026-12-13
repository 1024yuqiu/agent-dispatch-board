"""Domain errors. Each one maps to an HTTP status and a problem type slug."""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    status_code = 400
    slug = "bad-request"
    title = "Bad request"

    def __init__(self, detail: str, **extra: Any) -> None:
        super().__init__(detail)
        self.detail = detail
        self.extra: dict[str, Any] = extra


class NotFound(DomainError):
    status_code = 404
    slug = "not-found"
    title = "Not found"


class Forbidden(DomainError):
    status_code = 403
    slug = "forbidden"
    title = "Forbidden"


class ValidationFailed(DomainError):
    status_code = 422
    slug = "validation-failed"
    title = "Validation failed"


class Conflict(DomainError):
    status_code = 409
    slug = "conflict"
    title = "Conflict"


class ClaimRejected(Conflict):
    slug = "claim-rejected"
    title = "Claim rejected"


class FenceRejected(Conflict):
    """A write carried a missing or stale fencing token (generation)."""

    slug = "fence-rejected"
    title = "Write fenced"


class InvalidTransition(Conflict):
    slug = "invalid-transition"
    title = "Invalid status transition"


class StaleRevision(Conflict):
    """The holder acted on a brief revision that is no longer current.

    Unlike :class:`FenceRejected` the holder still owns the task: it must read and acknowledge
    the current revision (or receive a new grant) before it may complete the task.
    """

    slug = "stale-revision"
    title = "Brief revision is stale"


class RevisionConflict(Conflict):
    """A brief revision was submitted against an expected revision that is no longer current."""

    slug = "revision-conflict"
    title = "Brief changed concurrently"


class CompletionConflict(Conflict):
    """A review, check or reopen named a completion the task no longer rests on."""

    slug = "completion-conflict"
    title = "Completion changed"


class GenerationConflict(Conflict):
    """A reopen of unfinished work named a grant generation the task is no longer on."""

    slug = "generation-conflict"
    title = "Grant changed"


class CheckMismatch(Conflict):
    """A trusted check result names another check than the one the task requires."""

    slug = "check-mismatch"
    title = "Wrong trusted check"


class PreconditionRequired(DomainError):
    status_code = 428
    slug = "precondition-required"
    title = "Precondition required"


class IdempotencyKeyReused(DomainError):
    status_code = 422
    slug = "idempotency-key-reused"
    title = "Idempotency key reused"
