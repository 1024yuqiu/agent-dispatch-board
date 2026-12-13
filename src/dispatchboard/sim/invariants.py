"""Invariant checks over an event log: a strict replay, independent of the service code.

:func:`check_invariants` replays the append-only log of one or more tasks through its own state
machine and rejects anything the board could not have produced:

* every event type has its required fields with the right types; unknown types, duplicate ids,
  events before ``created`` or time going backwards are malformed;
* every status transition starts from the replayed status and has a known cause, and the actor
  is allowed to cause it (a report only by the live lease holder with the current generation,
  a reopen only by a manager, an expiry only by the system);
* manager-only events (create, revise, force takeover, revoke, review, forced claims) come from
  a manager;
* companion events are present and in order: a claim or takeover from a non-running task is
  followed by its ``status -> running``; a terminal report by its ``released``; a lease expiry of
  a running task by its expiry ``status``; a revocation of a non-queued task by its ``status``;
* a claim establishes both a new generation (previous + 1) and a live lease (``expires_at``
  after the claim); renewals never shorten a lease;
* every field is checked for its type and range before an event is handled (generations and
  revisions positive, percent 0-100, digests 64 hex characters, timestamps parseable, statuses
  and causes known); malformed input is a failed check, never an exception;
* digests are tracked per brief revision: a grant, an acknowledgement, a completion and a verdict
  must name the digest of the revision they are about;
* lease deadlines are tracked: a grant expires ``ttl_seconds`` after it was issued, a renewal
  moves the deadline to ``max(old, now + ttl)``, an expiry names the replayed deadline, follows
  the recorded policy (``requeue`` -> queued, ``block`` -> blocked) and keeps the generation;
* event ids are unique across the whole log;
* the final replayed state of each task matches its stored snapshot, if snapshots are given
  (including the bound digest, the lease deadline and the completion).

The results are grouped into named checks (see :data:`CHECK_NAMES`).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..clock import from_iso
from ..models import LEGACY, RECORDED, Event, EventFormats, Task

CHECK_NAMES = (
    "well_formed_history",
    "single_live_owner",
    "no_fenced_write_applied",
    "done_by_newest_generation",
    "lease_expired_once",
    "snapshot_matches",
)
STATUSES = frozenset({"queued", "running", "blocked", "done", "failed"})
TERMINAL = frozenset({"done", "failed"})
REPORT_TRANSITIONS = {
    "running": frozenset({"blocked", "done", "failed"}),
    "blocked": frozenset({"running", "done", "failed"}),
}
REOPEN_CAUSES = frozenset({"reopen", "review_rejected", "evidence_rejected"})
SYSTEM = "system"
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_FIELDS = (
    "status",
    "revision",
    "generation",
    "lease_owner",
    "generation_holder",
    "progress",
    "claimed_revision",
    "review_state",
    "review_method",
    "completion_event_id",
    "completed_revision",
    "completed_sha256",
    "claimed_sha256",
    "lease_expires_at",
    "completion_attribution",
    "evidence_state",
)
DEADLINE_SLACK = timedelta(milliseconds=1)
POLICY_DESTINATION = {"requeue": "queued", "block": "blocked"}
STATUS_CAUSES = frozenset(
    {
        "claim",
        "force_takeover",
        "lease_expired",
        "report",
        "release",
        "reopen",
        "review_rejected",
        "evidence_rejected",
    }
)
POSITIVE_INTS = {
    "created": ("revision",),
    "revised": ("revision", "previous_revision"),
    "claimed": ("generation", "revision"),
    "force_takeover": ("generation", "revision"),
    "renewed": ("generation",),
    "acknowledged": ("generation", "previous_generation", "revision"),
    "progress": ("generation",),
    "artifact": ("generation",),
    "lease_expired": ("generation",),
    "revoked": ("generation",),
    "reviewed": ("generation", "completion_event_id", "revision"),
}
TIMESTAMPS = {
    "claimed": ("expires_at",),
    "force_takeover": ("expires_at",),
    "renewed": ("expires_at",),
    "lease_expired": ("expired_at",),
}
REVIEW_METHODS = frozenset({"review", "trusted_check", "evidence_check", "manager_override"})
TRUSTED_PREFIX = "trusted:"

_REQUIRED: dict[str, dict[str, type | tuple[type, ...]]] = {
    "created": {"revision": int, "sha256": str, "title": str},
    "revised": {"revision": int, "previous_revision": int, "sha256": str, "title": str},
    "claimed": {
        "generation": int,
        "ttl_seconds": (int, float),
        "expires_at": str,
        "from_status": str,
        "forced": bool,
        "revision": int,
        "sha256": str,
    },
    "force_takeover": {
        "generation": int,
        "ttl_seconds": (int, float),
        "expires_at": str,
        "from_status": str,
        "new_owner": str,
        "reason": str,
        "revision": int,
        "sha256": str,
    },
    "renewed": {"generation": int, "ttl_seconds": (int, float), "expires_at": str},
    "acknowledged": {"generation": int, "previous_generation": int, "revision": int, "sha256": str},
    "progress": {"generation": int},
    "status": {"from": str, "to": str, "cause": str},
    "note": {"text": str},
    "artifact": {"generation": int, "name": str, "uri": str},
    "released": {"generation": int, "reason": str},
    "lease_expired": {"holder": str, "generation": int, "expired_at": str},
    "revoked": {"generation": int, "holder": str, "reason": str},
    "reviewed": {
        "verdict": str,
        "reason": str,
        "generation": int,
        "method": str,
        "completion_event_id": int,
        "revision": int,
    },
    "claim_rejected": {"reason": str},
    "fence_rejected": {"op": str, "reason": str},
}
# Fields that events of an earlier format may lack (see :class:`EventFormats`); each format gets
# only its own exemptions.
_OPTIONAL_BY_FORMAT: dict[int, dict[str, tuple[str, ...]]] = {
    # first release: grants name no revision
    1: {"claimed": ("revision", "sha256"), "force_takeover": ("revision", "sha256")},
    # second release: an acknowledgement kept the generation; verdicts named no completion
    2: {"acknowledged": ("previous_generation",), "reviewed": ("method", "completion_event_id")},
}


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class _Ev:
    id: int
    task_id: int
    ts: datetime
    actor: str
    type: str
    data: Mapping[str, Any]


class MalformedEvent(ValueError):
    pass


def _normalize(raw: Any) -> _Ev:
    if isinstance(raw, Event):
        return _Ev(raw.id, raw.task_id, raw.ts, raw.actor, raw.type.value, raw.data)
    if not isinstance(raw, Mapping):
        raise MalformedEvent(f"unreadable event {raw!r:.200}: not an object")
    try:
        ts = raw["ts"]
        data = raw.get("data")
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise MalformedEvent("data is not an object")
        when = ts if isinstance(ts, datetime) else from_iso(str(ts))
        if when.tzinfo is None:
            raise MalformedEvent(f"event {raw.get('id')!r}: timestamp without a time zone")
        when.astimezone(UTC)  # out of the representable range: OverflowError
        return _Ev(
            id=int(raw["id"]),
            task_id=int(raw["task_id"]),
            ts=when,
            actor=str(raw["actor"]),
            type=str(raw["type"]),
            data=dict(data),
        )
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError) as exc:
        raise MalformedEvent(f"unreadable event {raw!r:.200}: {exc!r}") from exc


def snapshot_of(task: Task | Mapping[str, Any]) -> dict[str, Any]:
    """The fields the replay can reproduce, from a :class:`Task` or an API task object."""
    if isinstance(task, Task):
        return {
            "status": task.status.value,
            "revision": task.revision,
            "generation": task.generation,
            "lease_owner": task.lease_owner,
            "generation_holder": task.generation_holder,
            "progress": task.progress,
            "claimed_revision": task.claimed_revision,
            "review_state": task.review_state.value if task.review_state else None,
            "review_method": task.review_method.value if task.review_method else None,
            "completion_event_id": task.completion_event_id,
            "completed_revision": task.completed_revision,
            "completed_sha256": task.completed_sha256,
            "claimed_sha256": task.claimed_sha256,
            "lease_expires_at": task.lease_expires_at,
            "completion_attribution": task.completion_attribution,
            "evidence_state": task.evidence_state.value if task.evidence_state else None,
        }
    if "lease_owner" in task:  # already in this shape
        shaped = {name: task.get(name) for name in SNAPSHOT_FIELDS}
        shaped["lease_expires_at"] = _as_time(shaped["lease_expires_at"])
        return shaped
    lease = task.get("lease")
    return {
        "status": task.get("status"),
        "revision": task.get("revision"),
        "generation": task.get("generation"),
        "lease_owner": lease.get("owner") if isinstance(lease, Mapping) else None,
        "generation_holder": task.get("generation_holder"),
        "progress": task.get("progress"),
        "claimed_revision": task.get("claimed_revision"),
        "review_state": task.get("review_state"),
        "review_method": task.get("review_method"),
        "completion_event_id": task.get("completion_event_id"),
        "completed_revision": task.get("completed_revision"),
        "completed_sha256": task.get("completed_sha256"),
        "claimed_sha256": task.get("claimed_sha256"),
        "lease_expires_at": _as_time(lease.get("expires_at"))
        if isinstance(lease, Mapping)
        else None,
        "completion_attribution": task.get("completion_attribution"),
        "evidence_state": task.get("evidence_state"),
    }


def _as_time(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    try:
        when = from_iso(str(value))
        when.astimezone(UTC)
        return when
    except (ValueError, OverflowError):
        return None


@dataclass
class _Expect:
    """A companion event that must come next (same task, same transaction)."""

    after: str
    type: str
    fields: dict[str, Any]
    actor: str | None


@dataclass
class _State:
    created: bool = False
    status: str | None = None
    revision: int = 0
    generation: int = 0
    holder: str | None = None
    expires: datetime | None = None
    gen_holder: str | None = None
    progress: int | None = None
    claimed_revision: int | None = None
    review_state: str | None = None
    review_method: str | None = None
    evidence_state: str | None = None  # evidence-presence observation, not a verdict
    acceptance: str | None = None
    # the completion a finished state rests on: (event id, revision, generation, actor, sha256)
    completion: tuple[int, int, int, str, str | None] | None = None
    digests: dict[int, str] = field(default_factory=dict)  # brief revision -> sha256
    claimed_sha: str | None = None
    grant_format: int = 3  # event format of the grant the binding came from
    # artifacts: event id -> (actor, generation, revision, sha256)
    artifacts: dict[int, tuple[str, Any, Any, Any]] = field(default_factory=dict)
    expired_generations: set[int] = field(default_factory=set)
    expect: list[_Expect] = field(default_factory=list)
    last_ts: datetime | None = None
    last_done: tuple[str, int] | None = None

    def live(self, at: datetime) -> bool:
        return self.holder is not None and self.expires is not None and self.expires > at

    def snapshot(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "revision": self.revision,
            "generation": self.generation,
            "lease_owner": self.holder,
            "generation_holder": self.gen_holder,
            "progress": self.progress,
            "claimed_revision": self.claimed_revision,
            "review_state": self.review_state,
            "review_method": self.review_method,
            "completion_event_id": self.completion[0] if self.completion else None,
            "completed_revision": self.completion[1] if self.completion else None,
            "completed_sha256": self.completion[4] if self.completion else None,
            "claimed_sha256": self.claimed_sha,
            "lease_expires_at": self.expires,
            "completion_attribution": None,
            "evidence_state": self.evidence_state,
        }


class _Replay:
    def __init__(
        self,
        managers: set[str],
        formats: EventFormats | None = None,
        expiry_policy: str | None = None,
    ) -> None:
        self.managers = managers
        self.formats = formats or EventFormats()
        self.expiry_policy = expiry_policy
        self.problems: dict[str, list[str]] = {name: [] for name in CHECK_NAMES}
        self.fence_log: Counter[tuple[int, str, Any]] = Counter()
        self.done_tasks = 0
        self.tasks = 0

    def bad(self, check: str, text: str) -> None:
        self.problems[check].append(text)

    # -- helpers -----------------------------------------------------------------------------

    def fmt(self, ev: _Ev) -> int:
        """The event format ``ev`` was written in (1, 2, or 3 for the current one)."""
        return self.formats.of(ev.id)

    def legacy(self, ev: _Ev) -> bool:
        """Written by the first or second release (rules shared by both formats)."""
        return self.fmt(ev) < 3

    def _fields_ok(self, ev: _Ev, where: str) -> bool:
        spec = _REQUIRED.get(ev.type)
        optional = _OPTIONAL_BY_FORMAT.get(self.fmt(ev), {}).get(ev.type, ())
        if spec is not None and optional:
            spec = {k: v for k, v in spec.items() if k not in optional}
        if spec is None:
            self.bad("well_formed_history", f"{where}: unknown event type {ev.type!r}")
            return False
        ok = True
        for name, kind in spec.items():
            value = ev.data.get(name)
            if value is None or (isinstance(value, bool) and kind is int):
                self.bad("well_formed_history", f"{where}: {ev.type} without {name!r}")
                ok = False
            elif not isinstance(value, kind):
                self.bad("well_formed_history", f"{where}: {ev.type} {name!r} has the wrong type")
                ok = False
        for name in ("sha256",):
            value = ev.data.get(name)
            if value is not None and not (isinstance(value, str) and SHA_RE.fullmatch(value)):
                self.bad("well_formed_history", f"{where}: {ev.type} has a malformed sha256")
                ok = False
        return ok and self._values_ok(ev, where)

    def _values_ok(self, ev: _Ev, where: str) -> bool:
        """Ranges and vocabularies, checked before any handler looks at the event."""
        d = ev.data
        problems: list[str] = []
        for name in POSITIVE_INTS.get(ev.type, ()):
            value = d.get(name)
            if value is not None and (not _is_int(value) or value < 1):
                problems.append(f"{name} {value!r} is not a positive integer")
        for name in TIMESTAMPS.get(ev.type, ()):
            if d.get(name) is not None and self._iso(d[name]) is None:
                problems.append(f"{name} {d[name]!r} is not a timestamp")
        percent = d.get("percent")
        if (
            ev.type == "progress"
            and percent is not None
            and (not _is_int(percent) or not 0 <= percent <= 100)
        ):
            problems.append(f"percent {percent!r} is not between 0 and 100")
        ttl = d.get("ttl_seconds")
        if ttl is not None and (
            isinstance(ttl, bool) or not isinstance(ttl, int | float) or not ttl > 0
        ):
            problems.append(f"ttl_seconds {ttl!r} is not a positive number")
        if ev.type in {"claimed", "force_takeover"} and d.get("from_status") not in STATUSES:
            problems.append(f"from_status {d.get('from_status')!r} is not a status")
        if ev.type == "status":
            for name in ("from", "to"):
                if d.get(name) not in STATUSES:
                    problems.append(f"{name} {d.get(name)!r} is not a status")
            if d.get("cause") not in STATUSES and d.get("cause") not in STATUS_CAUSES:
                problems.append(f"cause {d.get('cause')!r} is unknown")
            if d.get("cause") == "report" and self.fmt(ev) == 2:
                # the second release named the current revision, nothing else
                for name in ("generation", "revision"):
                    if not _is_int(d.get(name)) or d[name] < 1:
                        problems.append(f"report without a valid {name}")
            if d.get("cause") == "report" and self.fmt(ev) == 3:
                for name in ("generation", "revision"):
                    if not _is_int(d.get(name)) or d[name] < 1:
                        problems.append(f"report without a valid {name}")
                presented = d.get("presented_revision")
                if "presented_revision" not in d or (
                    presented is not None and (not _is_int(presented) or presented < 1)
                ):
                    problems.append("report without a valid presented_revision")
                if d.get("to") == "done" and (presented is None or d.get("sha256") is None):
                    problems.append("done without its revision and digest")
        if ev.type == "lease_expired" and d.get("policy", "requeue") not in POLICY_DESTINATION:
            problems.append(f"policy {d.get('policy')!r} is unknown")
        if ev.type == "reviewed":
            if d.get("verdict") not in {"accepted", "rejected"}:
                problems.append(f"verdict {d.get('verdict')!r} is unknown")
            method = d.get("method")
            if method is not None and method not in REVIEW_METHODS:
                problems.append(f"method {method!r} is unknown")
        for problem in problems:
            self.bad("well_formed_history", f"{where}: {ev.type} {problem}")
        return not problems

    def _digest(self, st: _State, ev: _Ev, where: str, revision: int, sha: Any) -> None:
        """``sha`` must be the digest of brief ``revision`` (when the event names one)."""
        fmt = self.fmt(ev)
        if sha is None and (fmt == 1 or (fmt == 2 and ev.type == "status")):
            return  # first-release grants and second-release completions name no digest
        known = st.digests.get(revision)
        if known is None or sha != known:
            self.bad(
                "well_formed_history",
                f"{where}: {ev.type} names sha256 {str(sha)[:12]} for revision {revision},"
                f" whose digest is {str(known)[:12]}",
            )

    def _require_manager(self, ev: _Ev, where: str, what: str) -> None:
        if ev.actor not in self.managers:
            self.bad("no_fenced_write_applied", f"{where}: {what} by non-manager {ev.actor}")

    def _holds(self, st: _State, ev: _Ev) -> bool:
        return (
            st.live(ev.ts) and ev.actor == st.holder and ev.data.get("generation") == st.generation
        )

    def _require_holder(self, st: _State, ev: _Ev, where: str, what: str) -> None:
        if not self._holds(st, ev):
            self.bad(
                "no_fenced_write_applied",
                f"{where}: {what} by {ev.actor} (generation {ev.data.get('generation')}) applied"
                f" without a live lease on generation {st.generation} (holder {st.holder})",
            )

    def _expire_check(self, st: _State, ev: _Ev, where: str) -> None:
        if st.holder is not None and not st.live(ev.ts):
            self.bad(
                "lease_expired_once",
                f"{where}: expired lease of {st.holder} replaced without lease_expired",
            )

    @staticmethod
    def _iso(value: Any) -> datetime | None:
        try:
            when = from_iso(str(value))
            when.astimezone(UTC)  # within the representable range
            return when
        except (ValueError, OverflowError):
            return None

    # -- the state machine -------------------------------------------------------------------

    def task(self, task_id: int, evs: list[_Ev], snapshot: Mapping[str, Any] | None) -> None:
        self.tasks += 1
        st = _State()
        for ev in evs:
            where = f"task {task_id} event {ev.id}"
            if st.last_ts is not None and ev.ts < st.last_ts:
                self.bad("well_formed_history", f"{where}: timestamp goes backwards")
            st.last_ts = ev.ts if st.last_ts is None or ev.ts > st.last_ts else st.last_ts
            expected = self._match_expectation(st, ev, where)
            if not self._fields_ok(ev, where):
                continue
            if not st.created and ev.type != "created":
                self.bad("well_formed_history", f"{where}: {ev.type} before created")
                continue
            handler: Callable[[_State, _Ev, str, bool], None] = getattr(self, f"_on_{ev.type}")
            try:
                handler(st, ev, where, expected)
            except Exception as exc:  # malformed input is a failed check, never a crash
                self.bad("well_formed_history", f"{where}: cannot be replayed ({exc!r})")
        for pending in st.expect:
            self.bad(
                "well_formed_history",
                f"task {task_id}: {pending.after} is missing its {pending.type} companion",
            )
        if st.status == "done":
            self.done_tasks += 1
            if st.last_done is None:
                self.bad("done_by_newest_generation", f"task {task_id}: done without a report")
            elif st.last_done[1] != st.generation or st.last_done[0] != st.gen_holder:
                self.bad(
                    "done_by_newest_generation",
                    f"task {task_id}: finished by {st.last_done[0]} with generation"
                    f" {st.last_done[1]}, newest is {st.generation} held by {st.gen_holder}",
                )
        if snapshot is not None:
            replayed = st.snapshot()
            if st.completion is not None:
                legacy = st.completion[0] <= self.formats.second_through
                replayed["completion_attribution"] = LEGACY if legacy else RECORDED
            for name in SNAPSHOT_FIELDS:
                if replayed[name] != snapshot.get(name):
                    self.bad(
                        "snapshot_matches",
                        f"task {task_id}: {name} is {snapshot.get(name)!r} in the store but"
                        f" {replayed[name]!r} after replaying the log",
                    )

    def _match_expectation(self, st: _State, ev: _Ev, where: str) -> bool:
        if not st.expect:
            return False
        want = st.expect[0]
        ok = (
            ev.type == want.type
            and (want.actor is None or ev.actor == want.actor)
            and all(ev.data.get(k) == v for k, v in want.fields.items())
        )
        st.expect.pop(0)
        if not ok:
            self.bad(
                "well_formed_history",
                f"{where}: expected {want.type} {want.fields} after {want.after}, got {ev.type}",
            )
        return ok

    def _on_created(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        if st.created:
            self.bad("well_formed_history", f"{where}: created twice")
            return
        self._require_manager(ev, where, "create")
        if ev.data["revision"] != 1:
            self.bad("well_formed_history", f"{where}: a task starts at revision 1")
        st.created, st.status, st.revision = True, "queued", 1
        acceptance = ev.data.get("acceptance")
        st.acceptance = acceptance if isinstance(acceptance, str) else None
        st.digests[1] = str(ev.data["sha256"])

    def _on_revised(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._require_manager(ev, where, "revise")
        d = ev.data
        if st.status in TERMINAL and not self.legacy(ev):
            # a finished task's brief changes only together with a reopen
            st.expect.append(
                _Expect("revision of a finished task", "revoked", {"reason": "reopen"}, ev.actor)
            )
        if d["previous_revision"] != st.revision or d["revision"] != st.revision + 1:
            self.bad(
                "well_formed_history",
                f"{where}: revision {d['previous_revision']} -> {d['revision']} but the brief is"
                f" at {st.revision}",
            )
        st.revision += 1
        st.digests[st.revision] = str(d["sha256"])

    def _grant(self, st: _State, ev: _Ev, where: str, owner: str, cause: str) -> None:
        d = ev.data
        if d["from_status"] != st.status:
            self.bad(
                "well_formed_history",
                f"{where}: {ev.type} from {d['from_status']} but the task is {st.status}",
            )
        if d["generation"] != st.generation + 1:
            self.bad(
                "single_live_owner",
                f"{where}: generation jumped from {st.generation} to {d['generation']}",
            )
        expires = self._iso(d["expires_at"])
        if expires is None or expires <= ev.ts:
            self.bad("single_live_owner", f"{where}: {ev.type} without a live lease")
        ttl = d.get("ttl_seconds")
        if expires is not None and ttl is not None:
            wanted = ev.ts + timedelta(seconds=float(ttl))
            if abs(expires - wanted) > DEADLINE_SLACK:
                self.bad(
                    "single_live_owner",
                    f"{where}: lease deadline {d['expires_at']} is not {ttl}s after the grant",
                )
        # A first-schema grant names no revision: it was bound to the one current then.
        bound = d.get("revision", st.revision) if self.fmt(ev) == 1 else d["revision"]
        if bound != st.revision:
            self.bad(
                "well_formed_history",
                f"{where}: grant bound to revision {bound}, brief is at {st.revision}",
            )
        self._digest(st, ev, where, int(bound), d.get("sha256"))
        finished = st.status in TERMINAL
        st.claimed_sha = st.digests.get(int(bound))
        st.holder = st.gen_holder = owner
        st.generation = int(d["generation"])
        st.expires = expires
        st.claimed_revision = int(bound)
        st.grant_format = self.fmt(ev)
        if finished:
            st.progress = None
            st.review_state = st.review_method = st.evidence_state = None
            st.completion = None
        if d["from_status"] != "running":
            st.expect.append(
                _Expect(
                    ev.type,
                    "status",
                    {
                        "from": d["from_status"],
                        "to": "running",
                        "cause": cause,
                        "generation": d["generation"],
                    },
                    ev.actor,
                )
            )

    def _on_claimed(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        if st.live(ev.ts):
            who = "its own" if st.holder == ev.actor else f"{st.holder}'s"
            self.bad("single_live_owner", f"{where}: {ev.actor} claimed over {who} live lease")
        self._expire_check(st, ev, where)
        if st.status in TERMINAL or ev.data["forced"]:
            if not ev.data["forced"]:
                self.bad("well_formed_history", f"{where}: {st.status} task claimed without force")
            self._require_manager(ev, where, "forced claim")
        self._grant(st, ev, where, ev.actor, "claim")

    def _on_force_takeover(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._require_manager(ev, where, "force takeover")
        live = st.live(ev.ts)
        evicted = ev.data.get("evicted")
        if evicted != (st.holder if live else None):
            self.bad(
                "well_formed_history",
                f"{where}: takeover says it evicted {evicted}, the live holder was"
                f" {st.holder if live else None}",
            )
        self._expire_check(st, ev, where)
        self._grant(st, ev, where, str(ev.data["new_owner"]), "force_takeover")

    def _on_renewed(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._require_holder(st, ev, where, "renew")
        expires = self._iso(ev.data["expires_at"])
        ttl = ev.data.get("ttl_seconds")
        if expires is None or (st.expires is not None and expires < st.expires):
            self.bad("single_live_owner", f"{where}: renewal shortened the lease")
        elif st.live(ev.ts) and ev.actor == st.holder:
            if ttl is not None and st.expires is not None:
                wanted = max(st.expires, ev.ts + timedelta(seconds=float(ttl)))
                if abs(expires - wanted) > DEADLINE_SLACK:
                    self.bad(
                        "single_live_owner",
                        f"{where}: renewal set the deadline to {ev.data['expires_at']}, not"
                        f" max(old deadline, now + {ttl}s)",
                    )
            st.expires = expires

    def _on_acknowledged(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        d = ev.data
        legacy_ack = self.fmt(ev) == 2 and "previous_generation" not in d
        # the acknowledging request carries the old generation; the event names the new one
        previous = d["generation"] if legacy_ack else d["previous_generation"]
        if not (st.live(ev.ts) and ev.actor == st.holder and previous == st.generation):
            self.bad(
                "no_fenced_write_applied",
                f"{where}: acknowledge by {ev.actor} (generation {previous}) applied without a"
                f" live lease on generation {st.generation} (holder {st.holder})",
            )
        if d["revision"] != st.revision:
            self.bad(
                "well_formed_history",
                f"{where}: acknowledged revision {d['revision']}, brief is at {st.revision}",
            )
        if "previous_revision" in d and d["previous_revision"] != st.claimed_revision:
            self.bad(
                "well_formed_history",
                f"{where}: acknowledgement says the grant was on revision"
                f" {d['previous_revision']}, it was on {st.claimed_revision}",
            )
        self._digest(st, ev, where, int(d["revision"]), d.get("sha256"))
        if d.get("expires_at") is not None and self._iso(d["expires_at"]) != st.expires:
            self.bad(
                "single_live_owner",
                f"{where}: acknowledgement changed the lease deadline to {d['expires_at']}",
            )
        st.claimed_sha = st.digests.get(int(d["revision"]))
        if not legacy_ack:
            if d["generation"] != st.generation + 1:
                self.bad(
                    "single_live_owner",
                    f"{where}: acknowledgement moved generation {st.generation} to"
                    f" {d['generation']}",
                )
            st.generation = int(d["generation"])
        st.claimed_revision = int(d["revision"])

    def _on_progress(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._require_holder(st, ev, where, "progress")
        percent = ev.data.get("percent")
        if percent is not None:
            st.progress = int(percent)

    def _on_status(self, st: _State, ev: _Ev, where: str, expected: bool) -> None:
        d = ev.data
        frm, to, cause = str(d["from"]), str(d["to"]), str(d["cause"])
        if to not in STATUSES:
            self.bad("well_formed_history", f"{where}: unknown status {to!r}")
            return
        if frm != st.status:
            self.bad(
                "well_formed_history", f"{where}: status from {frm} but the task is {st.status}"
            )
        if cause in {"claim", "force_takeover", "lease_expired"}:
            if not expected:
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: status {frm} -> {to} with cause {cause} that no {cause} event"
                    " explains",
                )
        elif cause == "report":
            self._require_holder(st, ev, where, f"status {to}")
            if to not in REPORT_TRANSITIONS.get(frm, frozenset()):
                self.bad("well_formed_history", f"{where}: report {frm} -> {to} is not allowed")
            fmt = self.fmt(ev)
            stale = st.claimed_revision != st.revision or d.get("revision") != st.revision
            if fmt == 3:
                stale = stale or d.get("presented_revision") != st.revision
            elif fmt == 2:
                # A second-release binding of a first-release grant was a backfill this replay
                # cannot reproduce; only the revision the report names is checked then.
                stale = d.get("revision") != st.revision or (
                    st.grant_format >= 2 and st.claimed_revision != st.revision
                )
            else:
                stale = False
            if to == "done" and stale:
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: done applied against revision {st.claimed_revision}, brief is at"
                    f" {st.revision}",
                )
            if (
                to == "failed"
                and self.fmt(ev) == 3
                and d.get("presented_revision") != st.claimed_revision
            ):
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: failure presented revision {d.get('presented_revision')}, the grant"
                    f" is bound to {st.claimed_revision}",
                )
            if to == "done":
                self._digest(st, ev, where, st.revision, d.get("sha256"))
                st.last_done = (ev.actor, int(d.get("generation", -1)))
                st.progress = 100
                st.completion = (
                    ev.id,
                    st.revision,
                    st.generation,
                    ev.actor,
                    st.digests.get(st.revision),
                )
            if to in TERMINAL:
                st.review_state = st.review_method = st.evidence_state = None
                if to == "failed":
                    st.completion = (
                        ev.id,
                        st.claimed_revision or 0,
                        st.generation,
                        ev.actor,
                        st.claimed_sha,
                    )
                st.expect.append(
                    _Expect(
                        "terminal report",
                        "released",
                        {"reason": to, "generation": st.generation},
                        ev.actor,
                    )
                )
        elif cause == "release":
            self._require_holder(st, ev, where, "release")
            if (frm, to) != ("running", "queued"):
                self.bad("well_formed_history", f"{where}: release moves running to queued")
            st.expect.append(_Expect("release", "released", {"reason": "released"}, ev.actor))
        elif cause in REOPEN_CAUSES:
            self._require_manager(ev, where, cause)
            if to != "queued" or frm not in {"done", "failed", "blocked"}:
                self.bad("well_formed_history", f"{where}: {cause} {frm} -> {to}")
            if self.fmt(ev) == 1 and st.holder is None:
                # the first schema revoked the holder implicitly, without a revoked event
                st.gen_holder, st.progress, st.claimed_revision = None, None, None
                st.review_state = st.review_method = st.claimed_sha = None
                st.evidence_state = None
                st.completion = None
            if st.gen_holder is not None or st.holder is not None:
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: {cause} without revoking {st.gen_holder or st.holder}",
                )
        else:
            self.bad("well_formed_history", f"{where}: unknown status cause {cause!r}")
        st.status = to

    def _on_released(self, st: _State, ev: _Ev, where: str, expected: bool) -> None:
        reason = ev.data["reason"]
        if reason in TERMINAL:
            if not expected:
                self.bad("no_fenced_write_applied", f"{where}: release({reason}) without a report")
        elif reason == "released":
            self._require_holder(st, ev, where, "release")
            if st.status == "running":
                self.bad("well_formed_history", f"{where}: running task released without status")
        elif reason == "reopened":
            self._require_manager(ev, where, "reopen release")
            if not st.live(ev.ts):
                self.bad("well_formed_history", f"{where}: reopen released a lease nobody held")
            st.expect.append(
                _Expect("reopen release", "revoked", {"generation": st.generation}, ev.actor)
            )
        else:
            self.bad("well_formed_history", f"{where}: unknown release reason {reason!r}")
        st.holder, st.expires = None, None

    def _on_lease_expired(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        d = ev.data
        gen = int(d["generation"])
        if ev.actor != SYSTEM:
            self.bad("no_fenced_write_applied", f"{where}: lease_expired recorded by {ev.actor}")
        if gen in st.expired_generations:
            self.bad("lease_expired_once", f"{where}: generation {gen} expired twice")
        st.expired_generations.add(gen)
        if st.holder is None or gen != st.generation or d["holder"] != st.holder:
            self.bad(
                "lease_expired_once",
                f"{where}: expiry of generation {gen} held by {d['holder']} does not match the"
                f" lease ({st.holder}, generation {st.generation})",
            )
        if st.expires is not None and st.expires > ev.ts:
            self.bad("lease_expired_once", f"{where}: lease reported expired before its deadline")
        recorded = self._iso(d["expired_at"])
        if st.expires is not None and (
            recorded is None or abs(recorded - st.expires) > DEADLINE_SLACK
        ):
            self.bad(
                "lease_expired_once",
                f"{where}: expiry names deadline {d['expired_at']}, the lease ended"
                f" {st.expires.isoformat()}",
            )
        policy = str(d.get("policy", "requeue"))
        if self.expiry_policy is not None and policy != self.expiry_policy and not self.legacy(ev):
            self.bad(
                "lease_expired_once",
                f"{where}: expiry applied policy {policy}, the board runs {self.expiry_policy}",
            )
        if st.status == "running":
            st.expect.append(
                _Expect(
                    "lease_expired",
                    "status",
                    {
                        "from": "running",
                        "to": POLICY_DESTINATION.get(policy, "queued"),
                        "cause": "lease_expired",
                        "generation": gen,
                    },
                    SYSTEM,
                )
            )
        st.holder, st.expires = None, None

    def _on_revoked(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        d = ev.data
        self._require_manager(ev, where, "revoke")
        if st.live(ev.ts):
            self.bad("no_fenced_write_applied", f"{where}: revoked while the lease was still live")
        if d["holder"] != st.gen_holder or d["generation"] != st.generation:
            self.bad(
                "well_formed_history",
                f"{where}: revoked {d['holder']} generation {d['generation']}, newest is"
                f" {st.gen_holder} generation {st.generation}",
            )
        if d["reason"] not in REOPEN_CAUSES:
            self.bad("well_formed_history", f"{where}: unknown revoke reason {d['reason']!r}")
        if d["reason"] == "review_rejected" and "rejected" not in (
            st.review_state,
            st.evidence_state,  # earlier releases let a failed evidence check reopen this way
        ):
            self.bad("well_formed_history", f"{where}: review_rejected without a rejection")
        if d["reason"] == "evidence_rejected" and st.evidence_state != "rejected":
            self.bad("well_formed_history", f"{where}: evidence_rejected without a failed check")
        st.gen_holder, st.progress, st.claimed_revision, st.review_state = None, None, None, None
        st.evidence_state = None
        st.holder, st.expires, st.review_method, st.completion = None, None, None, None
        st.claimed_sha = None
        if st.status != "queued":
            st.expect.append(
                _Expect(
                    "revoked",
                    "status",
                    {"from": st.status, "to": "queued", "cause": d["reason"]},
                    ev.actor,
                )
            )

    def _on_note(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._late_write(st, ev, where, "note", allow_comment=True)

    def _on_artifact(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self._late_write(st, ev, where, "artifact", allow_comment=False)
        d = ev.data
        st.artifacts[ev.id] = (ev.actor, d.get("generation"), d.get("revision"), d.get("sha256"))

    def _late_write(
        self, st: _State, ev: _Ev, where: str, kind: str, *, allow_comment: bool
    ) -> None:
        gen = ev.data.get("generation")
        live = st.live(ev.ts)
        if gen is None:
            if not allow_comment:
                self.bad("no_fenced_write_applied", f"{where}: {kind} without a generation")
            elif live and ev.actor not in self.managers:
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: {kind} by {ev.actor} without a generation applied while"
                    f" {st.holder} held a live lease",
                )
        elif live:
            if not self._holds(st, ev):
                self.bad(
                    "no_fenced_write_applied",
                    f"{where}: {kind} by {ev.actor} with generation {gen} applied while"
                    f" {st.holder} held generation {st.generation}",
                )
        elif gen != st.generation or ev.actor != st.gen_holder:
            self.bad(
                "no_fenced_write_applied",
                f"{where}: {kind} by {ev.actor} (generation {gen}) applied but the newest"
                f" generation {st.generation} belongs to {st.gen_holder}",
            )

    def _on_reviewed(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        d = ev.data
        self._require_manager(ev, where, "review")
        method = str(d.get("method") or ("evidence_check" if d.get("checker") else "review"))
        required = (
            st.acceptance.removeprefix(TRUSTED_PREFIX)
            if st.acceptance and st.acceptance.startswith(TRUSTED_PREFIX)
            else None
        )
        if method == "review" and required is not None and d["verdict"] == "accepted":
            # an acceptance without the required check's result is an override, whatever the
            # release that recorded it called it
            method = "manager_override"
        evidence = method == "evidence_check"
        if st.status != "done" or (not evidence and st.review_state is not None):
            self.bad(
                "well_formed_history",
                f"{where}: review of a {st.status} task (already {st.review_state})",
            )
        if d["verdict"] not in {"accepted", "rejected"}:
            self.bad("well_formed_history", f"{where}: unknown verdict {d['verdict']!r}")
        if d["generation"] != st.generation or d.get("done_by") != st.gen_holder:
            self.bad("well_formed_history", f"{where}: review names the wrong generation")
        legacy = self.fmt(ev) == 2 and "completion_event_id" not in d
        if not legacy:
            done = st.completion
            if done is None or d["completion_event_id"] != done[0] or d["revision"] != done[1]:
                self.bad(
                    "well_formed_history",
                    f"{where}: verdict names completion {d['completion_event_id']} (revision"
                    f" {d['revision']}), the task rests on {done[0] if done else None}"
                    f" (revision {done[1] if done else None})",
                )
            if done is not None and d.get("sha256") != done[4]:
                self.bad(
                    "well_formed_history",
                    f"{where}: verdict names sha256 {str(d.get('sha256'))[:12]}, the completion"
                    f" rests on {str(done[4])[:12]}",
                )
            if method not in REVIEW_METHODS:
                self.bad("well_formed_history", f"{where}: unknown review method {method!r}")
            if method == "trusted_check":
                self._trusted_check(st, ev, where)
                check = d.get("check")
                name = check.get("name") if isinstance(check, Mapping) else None
                if required is not None and name != required:
                    self.bad(
                        "no_fenced_write_applied",
                        f"{where}: accepted by trusted check {name!r}, the task requires"
                        f" {required!r}",
                    )
            if method == "manager_override" and (required is None or d["verdict"] != "accepted"):
                self.bad("well_formed_history", f"{where}: override of no required check")
            if evidence and self.fmt(ev) == 3:
                self._evidence_check(st, ev, where)
        if evidence:
            st.evidence_state = str(d["verdict"])
            return
        st.review_state = str(d["verdict"])
        st.review_method = method

    def _bound_artifacts(self, st: _State) -> set[int]:
        """The artifacts that are evidence of the current completion."""
        done = st.completion
        if done is None:
            return set()
        return {
            aid
            for aid, (actor, gen, rev, _) in st.artifacts.items()
            if aid < done[0] and (actor, gen, rev) == (done[3], done[2], done[1])
        }

    def _evidence_check(self, st: _State, ev: _Ev, where: str) -> None:
        ids = ev.data.get("evidence")
        if not isinstance(ids, list) or not all(_is_int(i) for i in ids):
            self.bad("well_formed_history", f"{where}: evidence check without its evidence ids")
        elif not set(ids) <= self._bound_artifacts(st):
            self.bad(
                "no_fenced_write_applied",
                f"{where}: evidence check names artifacts {sorted(set(ids))} that are not"
                " evidence of the completion",
            )
        elif (
            ev.data.get("checker") == "artifact-sha256"
            and ev.data["verdict"] == "accepted"
            and not any(
                isinstance(st.artifacts[i][3], str) and SHA_RE.fullmatch(st.artifacts[i][3])
                for i in ids
            )
        ):
            self.bad(
                "no_fenced_write_applied",
                f"{where}: artifact-sha256 accepted, but none of artifacts {sorted(set(ids))}"
                " carries a sha256",
            )

    def _trusted_check(self, st: _State, ev: _Ev, where: str) -> None:
        """A trusted check is pinned to an artifact bound to the completion it judges, names
        itself and its command, and pins a real digest that the artifact really carried."""
        check = ev.data.get("check")
        artifact = check.get("artifact") if isinstance(check, Mapping) else None
        if not isinstance(check, Mapping) or not isinstance(artifact, Mapping):
            self.bad("well_formed_history", f"{where}: trusted check without its pinned artifact")
            return
        for name in ("name", "command"):
            if not isinstance(check.get(name), str) or not check[name].strip():
                self.bad("well_formed_history", f"{where}: trusted check without its {name}")
        if not _is_int(check.get("exit_code")):
            self.bad("well_formed_history", f"{where}: trusted check without its exit code")
        done = st.completion
        event_id: Any = artifact.get("event_id")
        bound = st.artifacts.get(event_id) if _is_int(event_id) else None
        pinned = artifact.get("sha256")
        if (
            done is None
            or bound is None
            or event_id not in self._bound_artifacts(st)
            or not (isinstance(pinned, str) and SHA_RE.fullmatch(pinned))
            or not (isinstance(bound[3], str) and SHA_RE.fullmatch(bound[3]))
            or bound[3] != pinned
        ):
            self.bad(
                "no_fenced_write_applied",
                f"{where}: trusted check pinned to artifact {artifact.get('event_id')}, which is"
                " not evidence of the completion",
            )
        exit_code = check.get("exit_code")
        if (exit_code == 0) != (ev.data["verdict"] == "accepted"):
            self.bad("well_formed_history", f"{where}: verdict contradicts the check's exit code")

    def _on_claim_rejected(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        return None  # rejections change nothing

    def _on_fence_rejected(self, st: _State, ev: _Ev, where: str, _: bool) -> None:
        self.fence_log[(ev.task_id, ev.actor, ev.data.get("presented_generation"))] += 1


def check_invariants(
    events: Iterable[Event | Mapping[str, Any]],
    *,
    managers: Iterable[str],
    client_rejections: Sequence[Mapping[str, Any]] = (),
    snapshots: Mapping[int, Task | Mapping[str, Any]] | None = None,
    formats: EventFormats | None = None,
    expiry_policy: str | None = None,
) -> list[Check]:
    """Replay ``events`` and return one :class:`Check` per entry of :data:`CHECK_NAMES`.

    ``formats`` (``SqliteRepository.event_formats()``) says which events were written in an
    earlier release's event format; each is read with that format's rules and no others. With
    ``expiry_policy`` every expiry must have applied that policy.
    """
    replay = _Replay(set(managers), formats, expiry_policy)

    by_task: dict[int, list[_Ev]] = defaultdict(list)
    seen: set[int] = set()
    for raw in events:
        try:
            ev = _normalize(raw)
        except MalformedEvent as exc:
            replay.bad("well_formed_history", str(exc))
            continue
        if ev.id in seen:  # ids are global: one log, one sequence
            replay.bad("well_formed_history", f"task {ev.task_id} event {ev.id}: duplicate id")
            continue
        seen.add(ev.id)
        by_task[ev.task_id].append(ev)
    stored: dict[int, dict[str, Any]] = {}
    for tid, t in (snapshots or {}).items():
        try:
            stored[tid] = snapshot_of(t)
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            replay.bad("snapshot_matches", f"task {tid}: unreadable snapshot ({exc!r:.120})")
    for task_id in sorted(by_task):
        evs = sorted(by_task[task_id], key=lambda e: e.id)
        try:
            replay.task(task_id, evs, stored.get(task_id))
        except Exception as exc:  # a malformed history is a failed check, never a crash
            replay.bad("well_formed_history", f"task {task_id}: cannot be replayed ({exc!r:.120})")

    for task_id in sorted(set(stored) - set(by_task)):
        replay.bad("snapshot_matches", f"task {task_id}: stored but has no events")

    unmatched = Counter(replay.fence_log)
    for rejection in client_rejections:
        try:
            key = (
                int(rejection["task_id"]),
                str(rejection["agent"]),
                rejection.get("presented_generation"),
            )
        except (KeyError, TypeError, ValueError):
            replay.bad("no_fenced_write_applied", f"unreadable client rejection {rejection!r}")
            continue
        if unmatched[key] > 0:
            unmatched[key] -= 1
        else:
            replay.bad(
                "no_fenced_write_applied",
                f"client saw a fenced write {key} that is missing from the event log",
            )

    def _check(name: str, ok_detail: str) -> Check:
        problems = replay.problems[name]
        if problems:
            shown = "; ".join(problems[:5])
            more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
            return Check(name, False, shown + more)
        return Check(name, True, ok_detail)

    fenced = sum(replay.fence_log.values())
    return [
        _check("well_formed_history", f"{replay.tasks} task(s) replayed strictly"),
        _check("single_live_owner", "never two live owners; generations step by one"),
        _check(
            "no_fenced_write_applied",
            f"every applied write held the current grant; {fenced} fenced write(s) recorded",
        ),
        _check(
            "done_by_newest_generation",
            f"{replay.done_tasks} done task(s) finished by the newest generation",
        ),
        _check("lease_expired_once", "each lease expired at most once, never early"),
        _check(
            "snapshot_matches",
            f"{len(stored)} stored task(s) match the replay" if stored else "no snapshots given",
        ),
    ]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def all_ok(checks: Iterable[Check]) -> bool:
    return all(c.ok for c in checks)
