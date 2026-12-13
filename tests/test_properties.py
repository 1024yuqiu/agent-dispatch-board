"""Property-based tests (hypothesis): the service against an independent reference model.

``Model`` re-states the lease and fencing rules in a few lines of plain Python. For every random
operation it predicts the outcome (accepted, or which rejection and reason), the exact event
types appended and the resulting task state; the real service must agree on all three, and the
strict replay checker must accept the log after every step.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from dispatchboard.clock import FakeClock
from dispatchboard.errors import DomainError
from dispatchboard.models import Actor, Role, TaskStatus
from dispatchboard.service import DispatchService
from dispatchboard.sim.invariants import check_invariants
from dispatchboard.storage.sqlite import SqliteRepository

MANAGER = Actor("planner", Role.MANAGER)
WORKERS = [Actor(f"w{i}", Role.WORKER) for i in range(3)]
DEFAULT_TTL = 10.0
REPORT_TRANSITIONS = {
    "running": {"blocked", "done", "failed"},
    "blocked": {"running", "done", "failed"},
}

agents = st.sampled_from(WORKERS)
tasks = st.integers(min_value=1, max_value=2)
gen_offsets = st.sampled_from([None, -2, -1, 0, 0, 0, 1])

Outcome = tuple[str, str | None]  # ("ok", None) or (error class name, reason)


@dataclass
class TaskModel:
    status: str = "queued"
    generation: int = 0
    holder: str | None = None
    expires: datetime | None = None
    gen_holder: str | None = None
    progress: int | None = None
    revision: int = 1
    claimed: int | None = None


@dataclass
class Model:
    """The reference: what the board must do, written without looking at the service."""

    tasks: dict[int, TaskModel] = field(default_factory=dict)

    def live(self, t: TaskModel, now: datetime) -> bool:
        return t.holder is not None and t.expires is not None and t.expires > now

    def observe(self, t: TaskModel, now: datetime, events: list[str]) -> None:
        if t.holder is not None and t.expires is not None and t.expires <= now:
            events.append("lease_expired")
            if t.status == "running":
                events.append("status")
                t.status = "queued"
            t.holder = t.expires = None

    def fence(self, t: TaskModel, agent: str, presented: int | None, now: datetime) -> str | None:
        if self.live(t, now):
            if presented is None:
                return "missing_generation"
            if presented != t.generation:
                return "stale_generation"
            return None if t.holder == agent else "not_lease_holder"
        if presented is not None and presented != t.generation:
            return "stale_generation"
        if presented is not None and t.gen_holder == agent:
            return "lease_expired"
        return "no_lease"

    def grant(
        self, t: TaskModel, owner: str, now: datetime, ttl: float, kind: str, events: list[str]
    ) -> None:
        events.append(kind)
        if t.status != "running":
            events.append("status")
        if t.status in {"done", "failed"}:
            t.progress = None
        t.status, t.generation = "running", t.generation + 1
        t.holder = t.gen_holder = owner
        t.expires = now + timedelta(seconds=ttl)
        t.claimed = t.revision

    # Each operation works on a copy and returns (outcome, events, new state or None). A raised
    # (not recorded) rejection rolls the whole transaction back, so its state is the old one.

    def claim(
        self, t: TaskModel, agent: str, ttl: float, now: datetime
    ) -> tuple[Outcome, list[str], TaskModel]:
        ev: list[str] = []
        self.observe(t, now, ev)
        if self.live(t, now):
            ev.append("claim_rejected")
            reason = "held_by_you" if t.holder == agent else "held_by_other"
            return ("ClaimRejected", reason), ev, t
        if t.status in {"done", "failed"}:
            ev.append("claim_rejected")
            return ("ClaimRejected", "terminal_status"), ev, t
        self.grant(t, agent, now, ttl, "claimed", ev)
        return ("ok", None), ev, t

    def lease_write(
        self,
        t: TaskModel,
        agent: str,
        presented: int | None,
        now: datetime,
        op: str,
        arg: object,
        revision: int | None = None,
    ) -> tuple[Outcome, list[str], TaskModel]:
        ev: list[str] = []
        if op == "status" and arg in {"done", "failed"} and revision is None:
            return ("ValidationFailed", None), [], t  # validated before the transaction
        self.observe(t, now, ev)
        why = self.fence(t, agent, presented, now)
        if why is not None:
            ev.append("fence_rejected")
            return ("FenceRejected", why), ev, t
        if op == "renew":
            ev.append("renewed")
            wanted = now + timedelta(seconds=DEFAULT_TTL)
            t.expires = max(t.expires or wanted, wanted)
        elif op == "progress":
            ev.append("progress")
            t.progress = int(arg)  # type: ignore[call-overload]
        elif op == "release":
            if t.status == "running":
                ev.append("status")
                t.status = "queued"
            ev.append("released")
            t.holder = t.expires = None
        else:  # status report
            target = str(arg)
            if target not in REPORT_TRANSITIONS.get(t.status, set()):
                return ("InvalidTransition", None), [], t  # raised: rolled back
            if revision is not None and revision > t.revision:
                return ("ValidationFailed", None), [], t  # raised: rolled back
            if target == "done" and (t.claimed != t.revision or revision != t.revision):
                ev.append("fence_rejected")
                return ("StaleRevision", "stale_revision"), ev, t
            if target == "failed" and revision != t.claimed:  # a failure names its grant's
                ev.append("fence_rejected")
                return ("StaleRevision", "stale_revision"), ev, t
            ev.append("status")
            t.status = target
            if target in {"done", "failed"}:
                ev.append("released")
                t.holder = t.expires = None
                if target == "done":
                    t.progress = 100
        return ("ok", None), ev, t

    def force(
        self, t: TaskModel, owner: str, now: datetime
    ) -> tuple[Outcome, list[str], TaskModel]:
        ev: list[str] = []
        self.observe(t, now, ev)
        self.grant(t, owner, now, DEFAULT_TTL, "force_takeover", ev)
        return ("ok", None), ev, t

    def reopen(self, t: TaskModel, now: datetime) -> tuple[Outcome, list[str], TaskModel]:
        ev: list[str] = []
        self.observe(t, now, ev)
        if t.status == "running":
            return ("InvalidTransition", None), [], t
        reopenable = t.status in {"done", "failed", "blocked"} or (
            t.status == "queued" and (t.gen_holder is not None or t.progress is not None)
        )
        if not reopenable:
            return ("ValidationFailed", None), [], t
        if t.holder is not None:
            ev.append("released")
        if t.gen_holder is not None:
            ev.append("revoked")
        if t.status != "queued":
            ev.append("status")
        t.status, t.holder, t.expires, t.gen_holder, t.progress = "queued", None, None, None, None
        t.claimed = None
        return ("ok", None), ev, t

    def revise(
        self, t: TaskModel, reopen: bool, now: datetime
    ) -> tuple[Outcome, list[str], TaskModel]:
        """A changed brief, optionally reopening the task."""
        ev: list[str] = []
        self.observe(t, now, ev)
        if reopen and t.status == "running":
            return ("InvalidTransition", None), [], t
        reopenable = t.status in {"done", "failed", "blocked"} or (
            t.status == "queued" and (t.gen_holder is not None or t.progress is not None)
        )
        if not reopen and t.status in {"done", "failed"}:
            return ("InvalidTransition", None), [], t  # a finished brief changes only on reopen
        t.revision += 1
        ev.append("revised")
        if reopen and reopenable:
            _, more, t = self.reopen(t, now)
            ev += more
        return ("ok", None), ev, t

    def acknowledge(
        self, t: TaskModel, agent: str, presented: int | None, revision: int, now: datetime
    ) -> tuple[Outcome, list[str], TaskModel]:
        ev: list[str] = []
        self.observe(t, now, ev)
        why = self.fence(t, agent, presented, now)
        if why is not None:
            ev.append("fence_rejected")
            return ("FenceRejected", why), ev, t
        if revision != t.revision:
            ev.append("fence_rejected")
            return ("StaleRevision", "stale_revision"), ev, t
        if t.claimed != revision:
            ev.append("acknowledged")
            t.generation += 1
            t.claimed = revision
        return ("ok", None), ev, t


def _copy(t: TaskModel) -> TaskModel:
    return TaskModel(
        t.status,
        t.generation,
        t.holder,
        t.expires,
        t.gen_holder,
        t.progress,
        t.revision,
        t.claimed,
    )


class LeaseMachine(RuleBasedStateMachine):
    """Random interleavings of claims, renewals, writes, takeovers, reopens and clock jumps."""

    @initialize()
    def setup(self) -> None:
        self.clock = FakeClock()
        self.repo = SqliteRepository(":memory:")
        self.service = DispatchService(self.repo, self.clock, default_ttl=DEFAULT_TTL, max_ttl=100)
        self.model = Model()
        for i in (1, 2):
            self.service.create_task(MANAGER, f"task {i}", "body")
            self.model.tasks[i] = TaskModel()

    def teardown(self) -> None:
        if hasattr(self, "repo"):
            self.repo.close()

    def _generation(self, task_id: int, offset: int | None) -> int | None:
        return None if offset is None else self.model.tasks[task_id].generation + offset

    def _check(self, task_id: int, predict: object, act: object) -> None:
        """Run the real operation and compare outcome, events and state with the model."""
        now = self.clock.now()
        before = self.repo.max_event_id()
        outcome, events, after = predict(_copy(self.model.tasks[task_id]), now)  # type: ignore[operator]
        try:
            act()  # type: ignore[operator]
            actual: Outcome = ("ok", None)
        except DomainError as exc:
            actual = (type(exc).__name__, exc.extra.get("reason"))
        assert actual == outcome
        appended = [e.type.value for e in self.repo.get_events(after_id=before)]
        assert appended == events
        if outcome[0] in {"ok", "ClaimRejected", "FenceRejected", "StaleRevision"}:
            self.model.tasks[task_id] = after  # committed (rejections are recorded)
        task = self.service.get_task(task_id)
        expected = self.model.tasks[task_id]
        assert (
            task.status.value,
            task.generation,
            task.lease_owner,
            task.lease_expires_at,
            task.generation_holder,
            task.progress,
            task.revision,
            task.claimed_revision,
        ) == (
            expected.status,
            expected.generation,
            expected.holder,
            expected.expires,
            expected.gen_holder,
            expected.progress,
            expected.revision,
            expected.claimed,
        )

    @rule(agent=agents, task_id=tasks, ttl=st.integers(min_value=1, max_value=30))
    def claim(self, agent: Actor, task_id: int, ttl: int) -> None:
        self._check(
            task_id,
            lambda t, now: self.model.claim(t, agent.name, ttl, now),
            lambda: self.service.claim(agent, task_id, ttl_seconds=ttl),
        )

    @rule(agent=agents, task_id=tasks, offset=gen_offsets)
    def renew(self, agent: Actor, task_id: int, offset: int | None) -> None:
        gen = self._generation(task_id, offset)
        self._check(
            task_id,
            lambda t, now: self.model.lease_write(t, agent.name, gen, now, "renew", None),
            lambda: self.service.renew(agent, task_id, gen),
        )

    @rule(agent=agents, task_id=tasks, offset=gen_offsets, pct=st.integers(0, 100))
    def progress(self, agent: Actor, task_id: int, offset: int | None, pct: int) -> None:
        gen = self._generation(task_id, offset)
        self._check(
            task_id,
            lambda t, now: self.model.lease_write(t, agent.name, gen, now, "progress", pct),
            lambda: self.service.report_progress(agent, task_id, gen, percent=pct),
        )

    @rule(
        agent=agents,
        task_id=tasks,
        offset=gen_offsets,
        status=st.sampled_from(
            [TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.BLOCKED, TaskStatus.RUNNING]
        ),
        rev_offset=st.sampled_from([None, 0, 0, -1]),
    )
    def report_status(
        self,
        agent: Actor,
        task_id: int,
        offset: int | None,
        status: TaskStatus,
        rev_offset: int | None,
    ) -> None:
        gen = self._generation(task_id, offset)
        current = self.model.tasks[task_id].revision
        rev = None if rev_offset is None else max(1, current + rev_offset)
        self._check(
            task_id,
            lambda t, now: self.model.lease_write(
                t, agent.name, gen, now, "status", status.value, rev
            ),
            lambda: self.service.report_status(agent, task_id, gen, status, revision=rev),
        )

    @rule(task_id=tasks, reopen=st.booleans())
    def revise(self, task_id: int, reopen: bool) -> None:
        task = self.service.get_task(task_id)
        self._check(
            task_id,
            lambda t, now: self.model.revise(t, reopen, now),
            lambda: self.service.revise_task(
                MANAGER,
                task_id,
                task.title,
                f"{task.body}+",
                expected_revision=task.revision,
                reopen=reopen,
                expected_completion=task.completion_event_id,
                expected_generation=task.generation,
            ),
        )

    @rule(agent=agents, task_id=tasks, offset=gen_offsets, rev_offset=st.sampled_from([0, 0, -1]))
    def acknowledge(self, agent: Actor, task_id: int, offset: int | None, rev_offset: int) -> None:
        gen = self._generation(task_id, offset)
        rev = max(1, self.model.tasks[task_id].revision + rev_offset)
        self._check(
            task_id,
            lambda t, now: self.model.acknowledge(t, agent.name, gen, rev, now),
            lambda: self.service.acknowledge(agent, task_id, gen, rev),
        )

    @rule(agent=agents, task_id=tasks, offset=gen_offsets)
    def release(self, agent: Actor, task_id: int, offset: int | None) -> None:
        gen = self._generation(task_id, offset)
        self._check(
            task_id,
            lambda t, now: self.model.lease_write(t, agent.name, gen, now, "release", None),
            lambda: self.service.release(agent, task_id, gen),
        )

    @rule(agent=agents, task_id=tasks)
    def force(self, agent: Actor, task_id: int) -> None:
        self._check(
            task_id,
            lambda t, now: self.model.force(t, agent.name, now),
            lambda: self.service.force_takeover(
                MANAGER, task_id, reason="rebalance", new_owner=agent.name
            ),
        )

    @rule(task_id=tasks)
    def reopen(self, task_id: int) -> None:
        task = self.service.get_task(task_id)
        self._check(
            task_id,
            lambda t, now: self.model.reopen(t, now),
            lambda: self.service.revise_task(
                MANAGER,
                task_id,
                task.title,
                task.body,
                expected_revision=task.revision,
                reopen=True,
                expected_completion=task.completion_event_id,
                expected_generation=task.generation,
            ),
        )

    @rule(seconds=st.sampled_from([0.5, 1, 3, 9, 10, 11, 40]))
    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    @rule()
    def reap(self) -> None:
        now = self.clock.now()
        before = self.repo.max_event_id()
        expected: list[str] = []
        due = sorted(
            (t.expires, tid)
            for tid, t in self.model.tasks.items()
            if t.holder is not None and t.expires is not None and t.expires <= now
        )
        for _, tid in due:
            self.model.observe(self.model.tasks[tid], now, expected)
        assert sorted(self.service.reap_expired()) == sorted(tid for _, tid in due)
        appended = [e.type.value for e in self.repo.get_events(after_id=before)]
        assert sorted(appended) == sorted(expected)

    @invariant()
    def log_replays_cleanly(self) -> None:
        if not hasattr(self, "repo"):
            return
        tasks, _ = self.service.list_tasks()
        checks = check_invariants(
            self.repo.iter_events(), managers=[MANAGER.name], snapshots={t.id: t for t in tasks}
        )
        assert all(c.ok for c in checks), [c for c in checks if not c.ok]


TestLeaseMachine = LeaseMachine.TestCase
TestLeaseMachine.settings = settings(
    max_examples=80,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@settings(max_examples=80, deadline=None)
@given(
    writes=st.lists(
        st.tuples(st.sampled_from(WORKERS), st.integers(min_value=0, max_value=4)), max_size=12
    ),
    claims=st.lists(st.sampled_from(WORKERS), min_size=1, max_size=4),
)
def test_only_the_current_generation_of_the_holder_is_accepted(
    writes: list[tuple[Actor, int]], claims: list[Actor]
) -> None:
    clock = FakeClock()
    repo = SqliteRepository(":memory:")
    try:
        service = DispatchService(repo, clock, default_ttl=10)
        task_id = service.create_task(MANAGER, "t", "b").id
        holder = None
        for agent in claims:  # successive claims, each after the previous lease lapsed
            holder = agent
            service.claim(agent, task_id)
            clock.advance(10)
        # re-establish a live lease for the last claimant
        gen = service.claim(claims[-1], task_id).generation
        assert gen == len(claims) + 1
        for agent, presented in writes:
            expected = agent == holder and presented == gen
            try:
                service.add_note(agent, task_id, presented, "hello")
                accepted = True
            except DomainError:
                accepted = False
            assert accepted == expected
    finally:
        repo.close()
