"""Per-agent metrics computed purely from the append-only event log.

Nothing here reads the ``tasks`` table: the event log is the single source of truth, so the
same code can score a live board, a seeded history or a hand-written fixture.

Definitions (per agent):

* ``claimed``: distinct tasks the agent held a lease on (claim or force takeover).
* ``done``: distinct tasks the agent moved into ``done`` at least once.
* ``completed``: tasks whose *final* status is ``done`` and whose final ``done`` was written by
  the agent. ``completion_rate = completed / claimed``.
* ``first_pass``: tasks the agent moved into ``done`` that were never moved out of ``done``
  afterwards. ``first_pass_rate = first_pass / claimed``.
* ``reworked``: tasks the agent moved into ``done`` that were later moved out of ``done``
  (reopened). ``rework_rate = reworked / done``.
* ``blocked``: distinct claimed tasks that entered ``blocked`` while the agent held the newest
  generation. ``blocked_rate = blocked / claimed``.
* ``median/p90_minutes_to_done``: minutes from task creation to the final transition into
  ``done``, over the agent's completed tasks (wall clock, including queue time).
* ``claim_conflicts``, ``fenced_writes``: ``claim_rejected`` / ``fence_rejected`` events whose
  actor is the agent. ``lease_expiries``: ``lease_expired`` events whose holder was the agent.
  ``evicted``: force takeovers that evicted the agent.

Verified quality (per agent, from ``reviewed`` events of a manager review or a trusted check,
i.e. method ``review`` or ``trusted_check``; the agent is the one whose ``done`` was reviewed):

* ``reviewed``, ``accepted``, ``rejected_at_review``: review verdicts on the agent's dones.
  ``accepted_rate`` and ``rejected_at_review_rate`` use ``reviewed`` as denominator.
* ``reworked_after_acceptance``: accepted dones that were later moved out of ``done``.
  ``rework_after_acceptance_rate = reworked_after_acceptance / accepted``.

Manager overrides (``overridden``): a manager accepted a task that requires a trusted check
without that check's result. They are counted apart and are not verified quality.

Legacy verdicts (``legacy_reviewed``, ``legacy_accepted``): verdicts on a completion reported before
completions were recorded with their revision binding (event id up to ``legacy_through``, the
board's second event-format boundary), whatever their method. Their attribution is unverifiable,
so they never count as verified quality.

Evidence-presence checks (method ``evidence_check``: an artifact digest exists, the summary
mentions tests) only look at what the worker recorded. They are counted apart
(``evidence_checked``, ``evidence_passed``) and never as verified quality.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from typing import Any

from ..models import Event, EventType


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolation percentile (same as numpy's default). ``q`` in [0, 100]."""
    if not values:
        return None
    if not 0 <= q <= 100:
        raise ValueError("q must be between 0 and 100")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * q / 100
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


@dataclass
class AgentMetrics:
    agent: str
    claimed: int = 0
    done: int = 0
    completed: int = 0
    failed: int = 0
    first_pass: int = 0
    reworked: int = 0
    blocked: int = 0
    claim_conflicts: int = 0
    fenced_writes: int = 0
    lease_expiries: int = 0
    evicted: int = 0
    completion_rate: float | None = None
    first_pass_rate: float | None = None
    rework_rate: float | None = None
    blocked_rate: float | None = None
    median_minutes_to_done: float | None = None
    p90_minutes_to_done: float | None = None
    n_timed: int = 0
    # verified quality: decided by managers (reviews / acceptance checks), not by the worker
    reviewed: int = 0
    accepted: int = 0
    rejected_at_review: int = 0
    reworked_after_acceptance: int = 0
    accepted_rate: float | None = None
    rejected_at_review_rate: float | None = None
    rework_after_acceptance_rate: float | None = None
    # evidence presence only (not verification)
    evidence_checked: int = 0
    evidence_passed: int = 0
    evidence_pass_rate: float | None = None
    # verdicts on legacy completions (unverifiable attribution; never verified quality)
    legacy_reviewed: int = 0
    legacy_accepted: int = 0
    # acceptances that overrode a required trusted check (not verified quality)
    overridden: int = 0


@dataclass
class EvalReport:
    agents: list[AgentMetrics]
    tasks: int
    final_status: dict[str, int]
    event_totals: dict[str, int]
    first_event_at: str | None
    last_event_at: str | None
    last_event_id: int
    notes: list[str] = field(default_factory=list)
    reviews: dict[str, int] = field(default_factory=dict)
    evidence_checks: dict[str, int] = field(default_factory=dict)
    legacy_reviews: dict[str, int] = field(default_factory=dict)
    overrides: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def report_from_dict(raw: dict[str, Any]) -> EvalReport:
    """Rebuild a report from :meth:`EvalReport.to_dict` output (e.g. ``/api/metrics``)."""
    known = {f.name for f in fields(AgentMetrics)}
    agents = [AgentMetrics(**{k: v for k, v in a.items() if k in known}) for a in raw["agents"]]
    top = {f.name for f in fields(EvalReport)} - {"agents"}
    return EvalReport(agents=agents, **{k: v for k, v in raw.items() if k in top})


@dataclass
class _TaskTrace:
    created_at: datetime | None = None
    status: str | None = None
    holder: str | None = None
    claimants: set[str] = field(default_factory=set)
    done_by: set[str] = field(default_factory=set)
    last_done_by: str | None = None
    last_done_at: datetime | None = None
    reworked_by: set[str] = field(default_factory=set)
    blocked_by: set[str] = field(default_factory=set)
    failed_by: set[str] = field(default_factory=set)
    # agents whose done was followed by a reopen *before* they finished again
    pending_done: set[str] = field(default_factory=set)
    # agents whose done was accepted and not yet moved out of done
    accepted_pending: set[str] = field(default_factory=set)
    acceptance: str | None = None


def compute_metrics(events: Iterable[Event], *, legacy_through: int) -> EvalReport:
    """Per-agent metrics. Completions with an event id up to ``legacy_through`` are legacy.

    The boundary is required: pass ``repo.event_formats().second_through`` for a board's log
    (0 only for a log written entirely by the current release).
    """
    traces: dict[int, _TaskTrace] = defaultdict(_TaskTrace)
    conflicts: Counter[str] = Counter()
    fenced: Counter[str] = Counter()
    expiries: Counter[str] = Counter()
    evicted: Counter[str] = Counter()
    reviewed: Counter[str] = Counter()
    accepted: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    rework_after_accept: Counter[str] = Counter()
    review_totals: Counter[str] = Counter()
    evidence_checked: Counter[str] = Counter()
    evidence_passed: Counter[str] = Counter()
    evidence_totals: Counter[str] = Counter()
    legacy_reviewed: Counter[str] = Counter()
    legacy_accepted: Counter[str] = Counter()
    legacy_totals: Counter[str] = Counter()
    overridden: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    last_id = 0

    for ev in events:
        totals[ev.type.value] += 1
        last_id = max(last_id, ev.id)
        first_ts = ev.ts if first_ts is None or ev.ts < first_ts else first_ts
        last_ts = ev.ts if last_ts is None or ev.ts > last_ts else last_ts
        trace = traces[ev.task_id]
        data = ev.data
        if ev.type is EventType.CREATED:
            trace.created_at = ev.ts
            trace.status = "queued"
            acceptance = data.get("acceptance")
            trace.acceptance = acceptance if isinstance(acceptance, str) else None
        elif ev.type is EventType.CLAIMED:
            trace.holder = ev.actor
            trace.claimants.add(ev.actor)
        elif ev.type is EventType.FORCE_TAKEOVER:
            owner = str(data.get("new_owner") or ev.actor)
            if data.get("evicted"):
                evicted[str(data["evicted"])] += 1
            trace.holder = owner
            trace.claimants.add(owner)
        elif ev.type is EventType.CLAIM_REJECTED:
            conflicts[ev.actor] += 1
        elif ev.type is EventType.FENCE_REJECTED:
            fenced[ev.actor] += 1
        elif ev.type is EventType.LEASE_EXPIRED:
            if data.get("holder"):
                expiries[str(data["holder"])] += 1
        elif ev.type is EventType.REVIEWED:
            who = str(data.get("done_by") or trace.last_done_by or "unknown")
            verdict = str(data.get("verdict"))
            # second-release verdicts carry no method: an automatic checker was evidence only
            method = data.get("method") or ("evidence_check" if data.get("checker") else "review")
            if method == "evidence_check":
                evidence_checked[who] += 1
                evidence_totals[verdict] += 1
                if verdict == "accepted":
                    evidence_passed[who] += 1
                continue
            if (
                method == "review"
                and verdict == "accepted"
                and (trace.acceptance or "").startswith("trusted:")
            ):
                method = "manager_override"  # how earlier releases recorded an override
            check = data.get("check")
            if (
                method == "trusted_check"
                and verdict == "accepted"
                and (trace.acceptance or "").startswith("trusted:")
                and (check.get("name") if isinstance(check, dict) else None)
                != (trace.acceptance or "").removeprefix("trusted:")
            ):
                method = "manager_override"  # the third release accepted any check's name
            completion = data.get("completion_event_id")
            if ev.id <= legacy_through or (
                isinstance(completion, int) and completion <= legacy_through
            ):
                legacy_reviewed[who] += 1
                legacy_totals[verdict] += 1
                if verdict == "accepted":
                    legacy_accepted[who] += 1
                continue
            if method == "manager_override":
                overridden[who] += 1
                continue
            reviewed[who] += 1
            review_totals[verdict] += 1
            if verdict == "accepted":
                accepted[who] += 1
                trace.accepted_pending.add(who)
            else:
                rejected[who] += 1
        elif ev.type is EventType.STATUS:
            before = str(data.get("from"))
            after = str(data.get("to"))
            trace.status = after
            if before == "done" and after != "done":
                trace.reworked_by |= trace.pending_done
                trace.pending_done = set()
                for who in trace.accepted_pending:
                    rework_after_accept[who] += 1
                trace.accepted_pending = set()
            if after == "done":
                trace.done_by.add(ev.actor)
                trace.pending_done.add(ev.actor)
                trace.last_done_by = ev.actor
                trace.last_done_at = ev.ts
            elif after == "blocked" and trace.holder:
                trace.blocked_by.add(trace.holder)
            elif after == "failed":
                trace.failed_by.add(ev.actor)

    per_agent: dict[str, AgentMetrics] = {}
    times: dict[str, list[float]] = defaultdict(list)

    def metrics_for(name: str) -> AgentMetrics:
        if name not in per_agent:
            per_agent[name] = AgentMetrics(agent=name)
        return per_agent[name]

    final_status: Counter[str] = Counter()
    for trace in traces.values():
        final_status[trace.status or "unknown"] += 1
        for name in trace.claimants:
            metrics_for(name).claimed += 1
        for name in trace.done_by:
            m = metrics_for(name)
            m.done += 1
            if name in trace.reworked_by:
                m.reworked += 1
            else:
                m.first_pass += 1
        for name in trace.blocked_by:
            metrics_for(name).blocked += 1
        for name in trace.failed_by:
            metrics_for(name).failed += 1
        if trace.status == "done" and trace.last_done_by is not None:
            metrics_for(trace.last_done_by).completed += 1
            if trace.created_at is not None and trace.last_done_at is not None:
                minutes = (trace.last_done_at - trace.created_at).total_seconds() / 60
                times[trace.last_done_by].append(minutes)

    for name, count in conflicts.items():
        metrics_for(name).claim_conflicts = count
    for name, count in fenced.items():
        metrics_for(name).fenced_writes = count
    for name, count in expiries.items():
        metrics_for(name).lease_expiries = count
    for name, count in evicted.items():
        metrics_for(name).evicted = count
    for name in evidence_checked:
        m = metrics_for(name)
        m.evidence_checked = evidence_checked[name]
        m.evidence_passed = evidence_passed[name]
    for name in overridden:
        metrics_for(name).overridden = overridden[name]
    for name in legacy_reviewed:
        m = metrics_for(name)
        m.legacy_reviewed = legacy_reviewed[name]
        m.legacy_accepted = legacy_accepted[name]
    for name in set(reviewed) | set(accepted) | set(rejected):
        m = metrics_for(name)
        m.reviewed = reviewed[name]
        m.accepted = accepted[name]
        m.rejected_at_review = rejected[name]
        m.reworked_after_acceptance = rework_after_accept[name]

    for name, m in per_agent.items():
        m.completion_rate = _rate(m.completed, m.claimed)
        m.first_pass_rate = _rate(m.first_pass, m.claimed)
        m.rework_rate = _rate(m.reworked, m.done)
        m.blocked_rate = _rate(m.blocked, m.claimed)
        m.accepted_rate = _rate(m.accepted, m.reviewed)
        m.rejected_at_review_rate = _rate(m.rejected_at_review, m.reviewed)
        m.rework_after_acceptance_rate = _rate(m.reworked_after_acceptance, m.accepted)
        m.evidence_pass_rate = _rate(m.evidence_passed, m.evidence_checked)
        samples = times.get(name, [])
        m.n_timed = len(samples)
        median = percentile(samples, 50)
        p90 = percentile(samples, 90)
        m.median_minutes_to_done = None if median is None else round(median, 1)
        m.p90_minutes_to_done = None if p90 is None else round(p90, 1)

    agents = sorted(per_agent.values(), key=lambda m: (-m.claimed, m.agent))
    return EvalReport(
        agents=agents,
        tasks=len(traces),
        final_status=dict(sorted(final_status.items())),
        event_totals=dict(sorted(totals.items())),
        first_event_at=first_ts.isoformat() if first_ts else None,
        last_event_at=last_ts.isoformat() if last_ts else None,
        last_event_id=last_id,
        reviews=dict(sorted(review_totals.items())),
        evidence_checks=dict(sorted(evidence_totals.items())),
        legacy_reviews=dict(sorted(legacy_totals.items())),
        overrides=sum(overridden.values()),
        notes=[
            "Time to done is wall clock from creation, including time spent queued or blocked.",
            "Rates use the agent's claimed tasks as denominator, except rework (done tasks).",
            "Operational metrics trust the worker's own status reports. Verified quality comes"
            " only from manager reviews and trusted checks (a manager-side check against a"
            " pinned result); accepted and rejected rates use reviewed dones as denominator.",
            "Evidence-presence checks only look at what the worker recorded; they are reported"
            " separately and are not verification.",
            "An acceptance that overrides a required trusted check is counted apart, as an"
            " override, and is not verified quality.",
            "Verdicts on legacy completions (reported before completions were recorded with"
            " their revision binding) are counted apart and are not verified quality.",
        ],
    )
