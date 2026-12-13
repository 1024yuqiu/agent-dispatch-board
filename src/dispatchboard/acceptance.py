"""Acceptance: how a manager decides that a reported ``done`` is actually acceptable.

A worker reporting ``done`` is a claim, not evidence. A task can carry an acceptance requirement:

* ``review``: a manager (human or agent) records a verdict with ``dispatch review``;
* ``trusted:<name>``: the manager side runs a named check *outside the worker's copy*, against
  a result pinned by the sha256 of an artifact of the completion, and records the outcome with
  ``dispatch review --trusted-check`` (the board stores the result; it never runs commands);
* ``evidence:<id>``: an evidence-presence check from :data:`EVIDENCE_CHECKS`, evaluated on the
  manager side from the task's own log by ``dispatch check``. It only looks at what the worker
  recorded (an artifact digest, the words of a summary), so it is **not** verification: the
  evaluation layer reports it apart from verified quality.

Every outcome is a ``reviewed`` event bound to one completion (the status event that reported
``done``): its id, the brief revision and digest it was reported against, and the generation and
worker that reported it. Evidence is bound to the same completion: only artifacts written by the
completing generation, for the completed revision, before the completion event count. Artifacts
recorded later are kept in the log but cannot change a completion's evidence or its verdict.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from .models import VERIFIED_METHODS, Event, EventType, ReviewMethod, Task

__all__ = ["VERIFIED_METHODS", "ReviewMethod"]

REVIEW = "review"
EVIDENCE_PREFIX = "evidence:"
TRUSTED_PREFIX = "trusted:"
LEGACY_CHECKER_PREFIX = "checker:"  # the second release's name for evidence checks
CHECK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_FAILURE_WORDS = re.compile(r"\b(fail\w*|error\w*|broken)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class CheckResult:
    accepted: bool
    reason: str


@dataclass(frozen=True, slots=True)
class TrustedCheck:
    """The result of a check the manager side ran against a pinned worker result."""

    name: str
    artifact_sha256: str  # the pinned result: an artifact of the completion
    command: str
    exit_code: int
    output_sha256: str | None = None
    suite_sha256: str | None = None  # the exact set of checks (and their runner) that ran


@dataclass(frozen=True, slots=True)
class Evidence:
    """What one completion rests on."""

    completion: Event | None
    artifacts: list[Event] = field(default_factory=list)  # bound to the completion
    late_artifacts: list[Event] = field(default_factory=list)  # recorded after it

    def pinned(self, sha256: str) -> Event | None:
        return next((a for a in reversed(self.artifacts) if a.data.get("sha256") == sha256), None)


def completion_evidence(task: Task, events: Sequence[Event]) -> Evidence:
    """The completion event of ``task`` and the artifacts bound to it."""
    if task.completion_event_id is None:
        return Evidence(None)
    completion = next((e for e in events if e.id == task.completion_event_id), None)
    if completion is None:
        return Evidence(None)
    generation = completion.data.get("generation")
    bound, late = [], []
    for e in events:
        if e.type is not EventType.ARTIFACT:
            continue
        if e.id > completion.id:
            late.append(e)
        elif (
            e.actor == completion.actor
            and e.data.get("generation") == generation
            and e.data.get("revision") == task.completed_revision
        ):
            bound.append(e)
    return Evidence(completion, bound, late)


def _artifact_with_digest(evidence: Evidence) -> CheckResult:
    with_digest = [a for a in evidence.artifacts if a.data.get("sha256")]
    if with_digest:
        name = with_digest[-1].data.get("name")
        return CheckResult(True, f"artifact {name} of the completion carries a sha256")
    return CheckResult(False, "no artifact with a sha256 from the completing generation")


def _summary_mentions_tests(evidence: Evidence) -> CheckResult:
    message = str(evidence.completion.data.get("message") or "") if evidence.completion else ""
    if "test" not in message.lower():
        return CheckResult(False, "the completion summary does not mention tests")
    if _FAILURE_WORDS.search(message):
        return CheckResult(False, "the completion summary reports a failure")
    return CheckResult(True, "the completion summary reports tests (unverified)")


EVIDENCE_CHECKS: dict[str, Callable[[Evidence], CheckResult]] = {
    "artifact-sha256": _artifact_with_digest,
    "summary-mentions-tests": _summary_mentions_tests,
}


def validate_acceptance(value: str | None) -> str | None:
    """Return the normalized acceptance requirement or raise ``ValueError``."""
    if value is None or value == "":
        return None
    if value == REVIEW:
        return value
    if value.startswith(LEGACY_CHECKER_PREFIX):
        value = EVIDENCE_PREFIX + value.removeprefix(LEGACY_CHECKER_PREFIX)
    if value.startswith(EVIDENCE_PREFIX) and value.removeprefix(EVIDENCE_PREFIX) in EVIDENCE_CHECKS:
        return value
    if value.startswith(TRUSTED_PREFIX) and CHECK_NAME_RE.fullmatch(
        value.removeprefix(TRUSTED_PREFIX)
    ):
        return value
    known = ", ".join(sorted(EVIDENCE_PREFIX + name for name in EVIDENCE_CHECKS))
    raise ValueError(f"acceptance must be 'review', 'trusted:<check name>' or one of: {known}")


def trusted_check_name(requirement: str | None) -> str | None:
    """The trusted check a ``trusted:<name>`` requirement names."""
    if requirement is not None and requirement.startswith(TRUSTED_PREFIX):
        return requirement.removeprefix(TRUSTED_PREFIX)
    return None


def evidence_check_name(requirement: str | None) -> str | None:
    """The evidence check a requirement names (also for the legacy ``checker:`` spelling)."""
    if requirement is None:
        return None
    for prefix in (EVIDENCE_PREFIX, LEGACY_CHECKER_PREFIX):
        if requirement.startswith(prefix):
            return requirement.removeprefix(prefix)
    return None


def run_evidence_check(name: str, evidence: Evidence) -> CheckResult:
    if name not in EVIDENCE_CHECKS:
        raise ValueError(f"unknown evidence check {name!r}")
    return EVIDENCE_CHECKS[name](evidence)
