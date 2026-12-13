"""Seeded synthetic history and the live demo crew.

Six fictional agents with different working styles are modelled as generators that yield
"wait this many seconds". A scheduler resumes them in time order. Every state change goes through
:class:`~dispatchboard.service.DispatchService`, never through raw SQL, so the generated history
obeys every invariant the real service enforces (fencing, leases, immutable briefs).

* :class:`SimulatedScheduler` drives a :class:`~dispatchboard.clock.FakeClock`; nine weeks of
  history take seconds and the result depends only on the seed.
* :class:`RealtimeScheduler` uses the wall clock with compressed durations; ``serve --demo`` runs
  it in a background thread so the board moves while you watch.
"""

from __future__ import annotations

import contextlib
import heapq
import itertools
import logging
import math
import random
import threading
import time
from collections import Counter
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import ParamSpec, TypeVar

from .auth import DEMO_MANAGER
from .clock import FakeClock
from .errors import ClaimRejected, DomainError, FenceRejected
from .models import Actor, ReviewVerdict, Role, TaskFilter, TaskStatus
from .service import DispatchService

Step = Generator[float, None, None]
T = TypeVar("T")
P = ParamSpec("P")

HISTORY_START = datetime(2025, 3, 3, 8, 0, tzinfo=UTC)
SIM_LABEL = "sim"
log = logging.getLogger("dispatchboard.seed")


@dataclass(frozen=True, slots=True)
class AgentProfile:
    name: str
    style: str
    median_minutes: float
    sigma: float
    p_fail: float
    p_block: float
    p_sloppy: float
    p_pause: float
    p_grab: float
    ttl_minutes: float = 30.0


PROFILES: tuple[AgentProfile, ...] = (
    AgentProfile("kestrel", "fast but sloppy", 9, 0.8, 0.03, 0.03, 0.20, 0.010, 0.10),
    AgentProfile("tortoise", "slow but careful", 75, 0.6, 0.01, 0.04, 0.02, 0.005, 0.02),
    AgentProfile(
        "gremlin", "flaky: long pauses, misses renewals", 22, 1.0, 0.10, 0.05, 0.08, 0.14, 0.04
    ),
    AgentProfile("metronome", "steady and predictable", 30, 0.3, 0.02, 0.02, 0.04, 0.010, 0.02),
    AgentProfile("magpie", "grabby: races others for work", 16, 0.7, 0.04, 0.03, 0.08, 0.020, 0.35),
    AgentProfile(
        "owl", "asks many questions (often blocked)", 40, 0.7, 0.02, 0.22, 0.03, 0.010, 0.02
    ),
)

_AREAS = ("api", "billing", "search", "auth", "ui", "cli", "docs", "infra", "storage", "tests")
_VERBS = (
    ("Fix", "flaky test in the {area} suite"),
    ("Add", "retry with backoff to the {area} client"),
    ("Refactor", "{area} module into smaller functions"),
    ("Write", "docs for the {area} configuration options"),
    ("Investigate", "slow requests in {area}"),
    ("Upgrade", "dependencies used by {area}"),
    ("Add", "input validation to {area} endpoints"),
    ("Remove", "dead code from {area}"),
    ("Add", "metrics for {area} error rates"),
    ("Port", "{area} scripts to the new CLI"),
)
_CLARIFICATIONS = (
    "Clarification: keep the public interface unchanged.",
    "Clarification: the staging dataset is the source of truth.",
    "Clarification: backwards compatibility with v1 clients is required.",
    "Clarification: prefer a small, reviewable change over a full rewrite.",
)
_REWORK = (
    "Rework: the change missed the error path; add a test for it.",
    "Rework: the docs example does not run as written.",
    "Rework: the fix regressed the cold-start time; measure before and after.",
)
_REGRESSIONS = (
    "Regression found after release: reopen and add a test that reproduces it.",
    "Follow-up: the accepted change breaks an older client; restore compatibility.",
)
LATE_REGRESSION_RATE = 0.03


def make_brief(rng: random.Random, index: int) -> tuple[str, str, int, list[str]]:
    verb, rest = rng.choice(_VERBS)
    area = rng.choice(_AREAS)
    title = f"{verb} {rest.format(area=area)} (#{index})"
    body = (
        f"Context: part of the {area} hardening milestone.\n\n"
        f"Goal: {verb.lower()} {rest.format(area=area)}.\n\n"
        "Acceptance:\n"
        "- tests cover the new behaviour\n"
        "- no change to unrelated modules\n"
        f"- report the result as an artifact (estimate: {rng.choice((1, 2, 3, 5, 8))} points)\n"
    )
    priority = rng.choices((0, 1, 2, 3), weights=(70, 18, 9, 3))[0]
    labels = [area] + (["urgent"] if priority >= 2 else [])
    return title, body, priority, labels


# ----------------------------------------------------------------------------------------
# schedulers


class _Scheduler:
    def __init__(self) -> None:
        self._heap: list[tuple[float, int, Step]] = []
        self._seq = itertools.count()

    def spawn(self, gen: Step, delay: float = 0.0) -> None:
        heapq.heappush(self._heap, (self.now() + delay, next(self._seq), gen))

    def now(self) -> float:
        raise NotImplementedError

    def _step(self, gen: Step) -> None:
        try:
            wait = next(gen)
        except StopIteration:
            return
        heapq.heappush(self._heap, (self.now() + max(0.0, wait), next(self._seq), gen))


class SimulatedScheduler(_Scheduler):
    """Jumps a fake clock from one wake-up to the next."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self._origin = clock.now()
        self._t = 0.0
        super().__init__()

    def now(self) -> float:
        return self._t

    def run(self) -> None:
        while self._heap:
            when, _, gen = heapq.heappop(self._heap)
            if when > self._t:
                self._t = when
                self.clock.set(self._origin + timedelta(seconds=when))
            self._step(gen)


class RealtimeScheduler(_Scheduler):
    """Runs the same generators against the wall clock until ``stop`` is set."""

    def __init__(self, stop: threading.Event) -> None:
        self._start = time.monotonic()
        self._stop = stop
        super().__init__()

    def now(self) -> float:
        return time.monotonic() - self._start

    def _step(self, gen: Step) -> None:
        # A live demo must survive one misbehaving agent; the simulated history must not.
        try:
            super()._step(gen)
        except Exception:
            log.exception("live demo agent stopped")

    def run(self) -> None:
        while self._heap and not self._stop.is_set():
            when, _, gen = self._heap[0]
            delay = when - self.now()
            if delay > 0 and self._stop.wait(min(delay, 0.5)):
                return
            if delay > 0.5:
                continue
            heapq.heappop(self._heap)
            self._step(gen)


# ----------------------------------------------------------------------------------------
# the world


@dataclass
class World:
    service: DispatchService
    scheduler: _Scheduler
    rng: random.Random
    scale: float  # real seconds per simulated minute
    profiles: tuple[AgentProfile, ...] = PROFILES
    manager: Actor = field(default_factory=lambda: Actor(DEMO_MANAGER, Role.MANAGER))
    exclude_label: str | None = SIM_LABEL
    stopping: bool = False
    active_agents: int = 0
    created: int = 0
    handoffs: dict[str, list[int]] = field(default_factory=dict)
    claimed_at: dict[int, float] = field(default_factory=dict)
    reviews: list[tuple[float, int, int, str]] = field(default_factory=list)
    _seq: itertools.count[int] = field(default_factory=itertools.count)

    def minutes(self, value: float) -> float:
        return value * self.scale

    def call(self, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T | None:
        """Run a service call; domain rejections are expected and simply return ``None``."""
        try:
            return fn(*args, **kwargs)
        except DomainError:
            return None

    def schedule_review(self, task_id: int, kind: str, delay_minutes: float) -> None:
        due = self.scheduler.now() + self.minutes(delay_minutes)
        heapq.heappush(self.reviews, (due, next(self._seq), task_id, kind))

    def pick(self) -> int | None:
        tasks, _ = self.service.list_tasks(
            TaskFilter(
                statuses=(TaskStatus.QUEUED,),
                exclude_label=self.exclude_label,
                order="queue",
                limit=3,
                with_total=False,
            )
        )
        if not tasks:
            return None
        # mostly the head of the queue, sometimes the next one (agents are not perfectly fair)
        return tasks[0].id if len(tasks) == 1 or self.rng.random() < 0.8 else tasks[1].id

    def try_grab(self, actor: Actor) -> None:
        tasks, _ = self.service.list_tasks(
            TaskFilter(
                statuses=(TaskStatus.RUNNING,),
                exclude_label=self.exclude_label,
                limit=5,
                with_total=False,
            )
        )
        others = [t for t in tasks if t.lease_owner and t.lease_owner != actor.name]
        if others:
            target = self.rng.choice(others)
            self.call(self.service.claim, actor, target.id, ttl_seconds=60 * self.scale)


def agent_loop(world: World, profile: AgentProfile) -> Step:
    actor = Actor(profile.name, Role.WORKER)
    rng = world.rng
    svc = world.service
    ttl = world.minutes(profile.ttl_minutes)
    world.active_agents += 1
    world.handoffs.setdefault(profile.name, [])
    try:
        yield rng.uniform(0, world.minutes(10))
        fresh = True  # just finished something (or just started): look around once
        while True:
            handed = world.handoffs[profile.name]
            if handed:
                task_id = handed.pop(0)
                task = svc.get_task(task_id)
                if task.lease_owner != actor.name or not task.lease_live(svc.clock.now()):
                    continue
                generation, revision = task.generation, task.claimed_revision or task.revision
            else:
                if world.stopping:
                    return
                if fresh and rng.random() < profile.p_grab:
                    world.try_grab(actor)
                fresh = False
                picked = world.pick()
                if picked is None:
                    yield rng.uniform(world.minutes(5), world.minutes(20))
                    continue
                task_id = picked
                try:
                    granted = svc.claim(actor, task_id, ttl_seconds=ttl)
                    generation = granted.generation
                    revision = granted.claimed_revision or granted.revision
                except ClaimRejected:
                    yield world.minutes(1)
                    continue
            world.claimed_at[task_id] = world.scheduler.now()
            yield from work(world, profile, actor, task_id, generation, revision, ttl)
            world.claimed_at.pop(task_id, None)
            fresh = True
            yield rng.uniform(world.minutes(1), world.minutes(6))
    finally:
        world.active_agents -= 1


def work(
    world: World,
    profile: AgentProfile,
    actor: Actor,
    task_id: int,
    gen: int,
    revision: int,
    ttl: float,
) -> Step:
    rng = world.rng
    svc = world.service
    duration = world.minutes(
        max(0.5, rng.lognormvariate(math.log(profile.median_minutes), profile.sigma))
    )
    renew_every = ttl * 0.5
    pause_at = rng.uniform(0.15, 0.85) * duration if rng.random() < profile.p_pause else None
    elapsed = 0.0
    progressed = False
    while elapsed < duration:
        if pause_at is not None and elapsed + renew_every >= pause_at:
            yield max(0.0, pause_at - elapsed)
            # A long GC pause / suspended laptop: the agent misses its renewals.
            yield ttl * rng.uniform(1.4, 3.0)
            # Expected to be fenced: the lease is gone, and maybe someone else holds it.
            with contextlib.suppress(FenceRejected):
                svc.report_status(
                    actor, task_id, gen, TaskStatus.DONE, message="finished", revision=revision
                )
            return
        step = min(renew_every, duration - elapsed)
        yield step
        elapsed += step
        if not progressed and elapsed >= duration / 2:
            if (
                world.call(svc.report_progress, actor, task_id, gen, percent=50, message="halfway")
                is None
            ):
                return  # lost the lease (force takeover)
            progressed = True
        if (
            elapsed < duration
            and world.call(svc.renew, actor, task_id, gen, ttl_seconds=ttl) is None
        ):
            return
    roll = rng.random()
    if roll < profile.p_fail:
        failed = world.call(
            svc.report_status,
            actor,
            task_id,
            gen,
            TaskStatus.FAILED,
            message="could not reproduce",
            revision=svc.get_task(task_id).claimed_revision,  # a failure names its grant's
        )
        if failed and rng.random() < 0.6:
            world.schedule_review(task_id, "retry", rng.uniform(30, 600))
    elif roll < profile.p_fail + profile.p_block:
        blocked = world.call(
            svc.report_status,
            actor,
            task_id,
            gen,
            TaskStatus.BLOCKED,
            message="need a decision on scope",
        )
        if blocked:
            world.call(svc.release, actor, task_id, gen, reason="waiting for an answer")
            world.schedule_review(task_id, "answer", rng.uniform(20, 900))
    else:
        if rng.random() < 0.3:
            world.call(
                svc.add_artifact,
                actor,
                task_id,
                gen,
                name="summary.md",
                uri=f"artifact://task-{task_id}/summary",
            )
        done = world.call(
            svc.report_status,
            actor,
            task_id,
            gen,
            TaskStatus.DONE,
            message="ready",
            revision=revision,
        )
        if done:
            # The manager reviews every reported done; sloppy agents get rejected more often.
            verdict = "reject" if rng.random() < profile.p_sloppy else "accept"
            world.schedule_review(task_id, verdict, rng.uniform(10, 600))


def manager_loop(world: World, *, check_minutes: float = 20.0, stall_hours: float = 4.0) -> Step:
    rng = world.rng
    svc = world.service
    last_force_check = 0.0
    while True:
        now = world.scheduler.now()
        while world.reviews and world.reviews[0][0] <= now:
            _, _, task_id, kind = heapq.heappop(world.reviews)
            if world.stopping:
                continue
            task = svc.get_task(task_id)
            if kind in {"accept", "reject"}:
                if task.status is not TaskStatus.DONE or task.review_state is not None:
                    continue
                if kind == "accept":
                    world.call(
                        svc.review,
                        world.manager,
                        task_id,
                        ReviewVerdict.ACCEPTED,
                        reason="acceptance criteria met",
                        expected_completion=task.completion_event_id,
                    )
                    if rng.random() < LATE_REGRESSION_RATE:
                        world.schedule_review(task_id, "regression", rng.uniform(60, 2880))
                    continue
                note = rng.choice(_REWORK)
                reviewed = world.call(
                    svc.review,
                    world.manager,
                    task_id,
                    ReviewVerdict.REJECTED,
                    reason=note,
                    expected_completion=task.completion_event_id,
                )
                if reviewed is not None:
                    body = f"{reviewed.body.rstrip()}\n\n{note}\n"
                    world.call(
                        svc.revise_task,
                        world.manager,
                        task_id,
                        reviewed.title,
                        body,
                        expected_revision=reviewed.revision,
                    )
                continue
            note = rng.choice(_REGRESSIONS if kind == "regression" else _CLARIFICATIONS)
            body = f"{task.body.rstrip()}\n\n{note}\n"
            world.call(
                svc.revise_task,
                world.manager,
                task_id,
                task.title,
                body,
                expected_revision=task.revision,
                reopen=True,
                expected_completion=task.completion_event_id,
                expected_generation=task.generation,
            )
        if now - last_force_check >= world.minutes(60) and not world.stopping:
            last_force_check = now
            stalled = [
                tid
                for tid, since in world.claimed_at.items()
                if now - since > world.minutes(stall_hours * 60)
            ]
            for task_id in sorted(stalled)[:1]:
                world.claimed_at.pop(task_id, None)
                task = svc.get_task(task_id)
                if task.status is not TaskStatus.RUNNING or not task.lease_owner:
                    continue
                candidates = [p.name for p in world.profiles if p.name != task.lease_owner]
                target = rng.choice(candidates)
                forced = world.call(
                    svc.force_takeover,
                    world.manager,
                    task_id,
                    reason=f"stalled for more than {stall_hours:g}h; reassigning",
                    new_owner=target,
                    ttl_seconds=world.minutes(240),
                )
                if forced:
                    world.handoffs.setdefault(target, []).append(task_id)
        if world.stopping and world.active_agents == 0:
            return
        yield world.minutes(check_minutes)


def arrival_loop(
    world: World, n_tasks: int | None, per_day: float, *, wind_down_days: float = 0.25
) -> Step:
    rng = world.rng
    index = 0
    while n_tasks is None or index < n_tasks:
        index += 1
        title, body, priority, labels = make_brief(rng, index)
        world.service.create_task(
            world.manager, title, body, priority=priority, labels=labels, acceptance="review"
        )
        world.created += 1
        # busier on "weekdays": a gentle weekly rhythm keeps the charts realistic
        day = int(world.scheduler.now() / world.minutes(24 * 60)) % 7
        rate = per_day * (0.45 if day >= 5 else 1.2)
        yield world.minutes(rng.expovariate(rate / (24 * 60)))
    yield world.minutes(wind_down_days * 24 * 60)
    world.stopping = True


def reaper_loop(world: World, every_minutes: float = 5.0) -> Step:
    while not (world.stopping and world.active_agents == 0):
        world.service.reap_expired()
        yield world.minutes(every_minutes)


# ----------------------------------------------------------------------------------------
# entry points


@dataclass(frozen=True)
class SeedSummary:
    tasks: int
    events: int
    final_status: dict[str, int]
    started_at: datetime
    finished_at: datetime


def generate_history(
    service: DispatchService,
    clock: FakeClock,
    *,
    n_tasks: int = 2000,
    seed: int = 42,
    per_day: float = 30.0,
) -> SeedSummary:
    """Simulate weeks of board activity against ``service`` (which must use ``clock``)."""
    if service.clock is not clock:
        raise ValueError("the service must be driven by the same FakeClock")
    rng = random.Random(seed)
    started = clock.now()
    scheduler = SimulatedScheduler(clock)
    world = World(service=service, scheduler=scheduler, rng=rng, scale=60.0)
    scheduler.spawn(arrival_loop(world, n_tasks, per_day))
    for profile in world.profiles:
        scheduler.spawn(agent_loop(world, profile))
    scheduler.spawn(manager_loop(world))
    scheduler.spawn(reaper_loop(world))
    scheduler.run()
    # Make sure no lease survives the end of the history.
    clock.advance(service.max_ttl + 1)
    service.reap_expired(limit=10_000, budget=10_000)
    counts = service.repo.counts_by_status()
    return SeedSummary(
        tasks=world.created,
        events=service.repo.max_event_id(),
        final_status={k.value: v for k, v in counts.items()},
        started_at=started,
        finished_at=clock.now(),
    )


def run_live_crew(
    service: DispatchService,
    stop: threading.Event,
    *,
    seed: int = 7,
    seconds_per_minute: float = 0.25,
    per_day: float = 120.0,
) -> None:
    """Keep the demo board moving in real time until ``stop`` is set."""
    rng = random.Random(seed)
    scheduler = RealtimeScheduler(stop)
    world = World(service=service, scheduler=scheduler, rng=rng, scale=seconds_per_minute)
    scheduler.spawn(arrival_loop(world, None, per_day))
    for profile in world.profiles:
        scheduler.spawn(agent_loop(world, profile))
    scheduler.spawn(manager_loop(world, check_minutes=2.0, stall_hours=1.0))
    scheduler.run()


def summarize(summary: SeedSummary) -> str:
    status = ", ".join(f"{k}={v}" for k, v in sorted(Counter(summary.final_status).items()))
    days = (summary.finished_at - summary.started_at).total_seconds() / 86_400
    return (
        f"seeded {summary.tasks} tasks, {summary.events} events over {days:.1f} simulated days"
        f" ({status})"
    )
